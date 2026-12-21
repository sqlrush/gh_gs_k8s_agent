"""剧本点名的会话:明确会话(sessions)、人群(crowds)、定时作业(jobs)、后台线程(background)。

明确会话:
  - id: A
    pid: 140213876543232
    app: report-svc
    user: rpt_user
    client: 10.31.21.5
    backend_start: T-41m
    xact: {begin: T-40m}                 # end 不写 = 至今未结束
    xid: 9881234567                      # 有写入时的事务号(可选)
    steps:                               # 每一步从 at 起;有 sql 的在 end 前是活跃,之后空闲(事务开着就是事务内空闲)
      - {at: T-40m, sql: 2840416633, end: T-39m24s}
      - {at: T-10m, text: "ALTER TABLE ...", wait: {lock: {relation: trade.t_order, mode: AccessExclusiveLock}}}
      - {at: T-5m, sql: 1185530294, end: T+15m, shell: true}   # shell: 过程外壳,内层由 SQL 负载给出(库级不重复计)
      - {at: T-20m, sql: 2846113907, mem_mb: [[T-20m, 69], [T+1m30s, 15640]]}   # mem_mb:会话内存,常数或曲线
                                         #   (折线 / 阶梯;超出会话 mem_mb 的部分是执行内存,峰值取到此刻为止的最大值)
    locks: [{relation: trade.t_order, mode: AccessShareLock, at: T-40m}]   # 持有到事务结束(或 until)
人群(一批行为相同的会话,数量是曲线):
  - id: waiters
    app: order-svc
    on_pool: order-svc                   # 借用该应用连接池的连接(写 应用/批次 指定批次);不写就是新建的连接
    count: [[T-10m, 0], [T-9m54s, 160]]
    sql: [{id: 1736620984, weight: 3}, {id: 2045893311, weight: 1, mode: RowExclusiveLock}]
    wait: {lock: {relation: trade.t_order, mode: AccessShareLock}}   # 或 {event: DataFileRead} 或 {mix: {cpu: 0.3, DataFileRead: 0.7}}
    # 锁的写法:{relation: 表} / {tuple: 表, row: "(1873,12)"}(行锁排队) / {xid_of: "explicit:C"}(等某会话的事务号)
    # 排在同一行上:wait: {lock: {tuple: 表, row: "(页,偏移)"}, behind: {xid_of: "explicit:H"}} —— 队首(这次请求最早的成员)
    #   持这一行的 tuple 锁、等 H 的事务号,其余等队首的 tuple 锁(见 model/crowd_queue.py)
    cycle: 30s                          # 可选:每个成员每 30 秒重发一次(应用超时取消、新请求补进;连接不变,
                                         #   query_start / 等待起点跟着这次请求走,相位按成员错开);不写 = 一直等到现在
定时作业(固定一个连接,周期性执行):
  - id: dashboard
    pid: 140217755210496
    app: report-svc
    sql: 3307719264
    first: D-1 20:00:03
    every: 10m
    durations: {min: 198, max: 231}      # 或列表 [213, 205, ...](按次序循环)
    wait: {mix: {cpu: 0.3, DataFileRead: 0.7}}
    body: [{sql: 2207341790, dur: 61.8}, ...]   # 可选:过程体内依次执行的语句(见 model/job_body.py);写了就不写 durations
    connect: per_run                     # 可选:调度器每次运行才连上来、跑完断开(两次运行之间没有这条会话);
                                         #   每次是新连接:pid、端口按运行序号生成(所以不能写 pid / port / backend_start);
                                         #   不写 = 固定一条长连接,两次运行之间空闲
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import noise, series, sqltext, timespec
from . import crowd_queue, job_body
from . import relay as relay_mod
from ..series import Curve
from ..world import WorldDoc, WorldError
from .session_types import LockReq, client_port, lock_req, lw_thread_id, thread_id

PER_RUN_LEAD_S = (0.15, 0.45)    # connect: per_run:每次建连接比发出 CALL 早零点几秒(按次确定性抖动)


@dataclass(frozen=True)
class Step:
    at: float
    sql_id: int
    text: str
    end: Optional[float]
    wait: Mapping[str, Any]
    state: str
    granted_at: Optional[float]
    mem_mb: Optional[float]        # 曲线写法时是曲线的最大值(只用来判断「写没写」与兜底)
    shell: bool = False            # 过程外壳(shell: true):内层语句由 SQL 负载给出,库级汇总跳过它(同 job_body 的外壳)
    mem_curve: Optional[Curve] = None   # mem_mb 写成折线 / 阶梯时:执行内存随时间变(如哈希表一直在长)

    def mem_at(self, t: float) -> Optional[float]:
        """t 时刻这一步的会话内存(没写 mem_mb 返回 None)。"""
        return self.mem_curve.value(t) if self.mem_curve is not None else self.mem_mb

    def mem_peak(self, t: float) -> Optional[float]:
        """这一步从开始到 t(不超过结束)为止会话内存的最大值。"""
        if self.mem_curve is None:
            return self.mem_mb
        hi = max(self.at, t if self.end is None else min(t, self.end))
        return self.mem_curve.max_between(self.at, hi)


@dataclass(frozen=True)
class Explicit:
    id: str
    instance: str
    pid: int
    app: str
    user: str
    db: str
    client: str
    port: int
    backend_start: float
    end: Optional[float]
    xact_begin: Optional[float]
    xact_end: Optional[float]
    xid: Optional[int]
    steps: Tuple[Step, ...]
    locks: Tuple[LockReq, ...]
    lock_until: Mapping[int, Optional[float]]
    mem_mb: float


@dataclass(frozen=True)
class CrowdSql:
    sql_id: int
    weight: float
    mode: str


@dataclass(frozen=True)
class Crowd:
    id: str
    instance: str
    app: str
    user: str
    db: str
    on_pool: str
    count: Curve
    sqls: Tuple[CrowdSql, ...]
    wait: Mapping[str, Any]
    state: str
    xact: bool
    mem_mb: Curve
    subnet: str
    cycle: float = 0.0          # >0:每个成员每 cycle 秒重发一次请求(应用超时取消再补进),相位按成员错开
    client: str = ""            # 扩展 app_identity:应用写了 client 时,不借连接池的成员也固定用这个地址


@dataclass(frozen=True)
class Job:
    id: str
    instance: str
    pid: int
    app: str
    user: str
    db: str
    client: str
    port: int
    backend_start: float
    sql_id: int
    first: float
    every: float
    until: float
    durations: Tuple[float, ...]
    dur_range: Optional[Tuple[float, float]]
    wait: Mapping[str, Any]
    mem_mb: float
    body: Tuple[job_body.BodyStep, ...] = ()       # 过程体(model/job_body.py);空 = 普通作业
    per_run: bool = False                          # connect: per_run —— 每次运行才建连接,跑完断开

    def run(self, i: int) -> Tuple[float, float]:
        start = self.first + i * self.every
        if self.body:
            return start, start + job_body.total(self.body, i)
        if self.durations:
            return start, start + self.durations[i % len(self.durations)]
        lo, hi = self.dur_range or (1.0, 1.0)
        return start, start + lo + noise.unit("jobdur", self.id, i) * (hi - lo)

    def pid_of(self, i: int) -> int:
        """第 i 次运行所在会话的线程号:per_run 每次是新连接、新线程,按运行序号生成;长连接始终是同一个。"""
        return thread_id("job", self.id, i) if self.per_run else self.pid

    def lwtid_of(self, i: int) -> int:
        return lw_thread_id("job", self.id, i) if self.per_run else lw_thread_id("job", self.id)

    def port_of(self, i: int) -> int:
        return client_port("job", self.id, i) if self.per_run else self.port

    def connected_at(self, i: int, start: float) -> float:
        """第 i 次运行所在会话的 backend_start:per_run 比这次 CALL 早零点几秒;长连接是作业的 backend_start。"""
        if not self.per_run:
            return self.backend_start
        lo, hi = PER_RUN_LEAD_S
        return start - (lo + noise.unit("jobconn", self.id, i) * (hi - lo))

    def runs_between(self, a: float, b: float) -> List[Tuple[int, float, float]]:
        """[a, b] 内有交集的各次运行(序号, 开始, 结束)。"""
        if self.every <= 0:
            return []
        lo = max(0, int(math.floor((a - self.first) / self.every)) - 1)
        out = []
        i = lo
        while True:
            s, e = self.run(i)
            if s > b or s > self.until:
                break
            if e >= a:
                out.append((i, s, e))
            i += 1
        return out


@dataclass(frozen=True)
class Background:
    name: str
    instance: str
    pid: int
    app: str
    user: str
    db: str
    state: str
    query: str
    wait_event: str
    since: float


def _lock(spec: Mapping[str, Any], doc: WorldDoc, default_at: float) -> LockReq:
    since = doc.at(spec["at"]) if "at" in spec else default_at
    req = lock_req(spec, "ShareLock" if "xid_of" in spec else ("ExclusiveLock" if "tuple" in spec else "AccessShareLock"), since)
    if req is None:
        raise WorldError("锁要写 relation、tuple 或 xid_of:%r" % (dict(spec),))
    return req


def _step(spec: Mapping[str, Any], doc: WorldDoc) -> Step:
    text = str(spec.get("text", "")).strip()
    sid = int(spec.get("sql", 0) or 0) or (sqltext.unique_sql_id(text) if text else 0)   # 只写正文的语句也有编号(同真库)
    return Step(at=doc.at(spec["at"]), sql_id=sid, text=text,
                end=doc.at_or_none(spec.get("end")), wait=dict(spec.get("wait") or {}), state=str(spec.get("state", "")),
                granted_at=doc.at_or_none(spec.get("granted_at")), shell=bool(spec.get("shell", False)),
                **_step_mem(spec.get("mem_mb"), doc))


def _step_mem(raw: Any, doc: WorldDoc) -> Dict[str, Any]:
    """steps[].mem_mb:常数,或折线 / 阶梯(series 写法)。曲线时 mem_mb 记曲线的最大值。"""
    if raw is None:
        return {"mem_mb": None, "mem_curve": None}
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return {"mem_mb": float(raw), "mem_curve": None}
    try:
        curve = series.parse(raw, doc.question_clock)
    except (series.CurveError, timespec.TimeSpecError, TypeError, ValueError, KeyError) as exc:
        raise WorldError("步骤的 mem_mb 要写成数字或曲线([[时刻, MB], …] / {step: [...]}):%r(%s)" % (raw, exc))
    return {"mem_mb": max(v for _, v in curve.points), "mem_curve": curve}


def _explicit(spec: Mapping[str, Any], doc: WorldDoc, apps: Mapping[str, Any], primary: str) -> Explicit:
    sid = str(spec["id"])
    app = str(spec.get("app", ""))
    xact = spec.get("xact") or {}
    start = doc.at(spec.get("backend_start", spec["steps"][0]["at"] if spec.get("steps") else "T-1h"))
    locks = tuple(_lock(l, doc, start) for l in spec.get("locks") or [])
    return Explicit(
        id=sid, instance=str(spec.get("instance", primary)), pid=int(spec.get("pid") or thread_id("explicit", sid)),
        app=app, user=str(spec.get("user", (apps.get(app) or {}).get("user", ""))),
        db=str(spec.get("db", (apps.get(app) or {}).get("db", doc.raw.get("business_db", "postgres")))),
        client=str(spec.get("client", "10.31.9.%d" % (11 + int(noise.unit("cl", sid) * 40)))),
        port=int(spec.get("port") or client_port("explicit", sid)), backend_start=start, end=doc.at_or_none(spec.get("end")),
        xact_begin=doc.at_or_none(xact.get("begin")), xact_end=doc.at_or_none(xact.get("end")),
        xid=int(spec["xid"]) if spec.get("xid") else None, steps=tuple(_step(s, doc) for s in spec.get("steps") or []),
        locks=locks, lock_until={i: doc.at_or_none(l.get("until")) for i, l in enumerate(spec.get("locks") or [])},
        mem_mb=float(spec.get("mem_mb", 5.0)))


def _crowd(spec: Mapping[str, Any], doc: WorldDoc, apps: Mapping[str, Any], primary: str) -> Crowd:
    app = str(spec.get("app", ""))
    sqls = []
    for item in spec.get("sql") or []:
        item = item if isinstance(item, dict) else {"id": item}
        sqls.append(CrowdSql(int(item["id"]), float(item.get("weight", 1.0)), str(item.get("mode", ""))))
    if not sqls:
        raise WorldError("人群 %s 没写 sql" % spec.get("id"))
    crowd_queue.validate(str(spec.get("id")), spec.get("wait") or {})
    app_spec = apps.get(app) or {}
    return Crowd(id=str(spec["id"]), instance=str(spec.get("instance", primary)), app=app,
                 user=str(spec.get("user", app_spec.get("user", ""))), db=str(spec.get("db", app_spec.get("db", doc.raw.get("business_db", "postgres")))),
                 on_pool=str(spec.get("on_pool", "")), count=series.parse(spec.get("count", 0), doc.question_clock),
                 sqls=tuple(sqls), wait=dict(spec.get("wait") or {}), state=str(spec.get("state", "active")),
                 xact=bool(spec.get("xact", False)), mem_mb=series.parse(spec.get("mem_mb", 6.0), doc.question_clock),
                 subnet=str(app_spec.get("subnet", "10.31.40")), cycle=_crowd_cycle(spec),
                 client=str(app_spec.get("client") or ""))


def _crowd_cycle(spec: Mapping[str, Any]) -> float:
    if spec.get("cycle") is None:
        return 0.0
    cycle = float(timespec.duration(spec["cycle"]))
    if cycle <= 0:
        raise WorldError("人群 %s 的 cycle 要大于 0(例:30s):%r" % (spec.get("id"), spec["cycle"]))
    return cycle


def _job(spec: Mapping[str, Any], doc: WorldDoc, apps: Mapping[str, Any], primary: str) -> Job:
    jid = str(spec["id"])
    app = str(spec.get("app", ""))
    durs = spec.get("durations") or {}
    first = doc.at(spec["first"])
    return Job(id=jid, instance=str(spec.get("instance", primary)), pid=int(spec.get("pid") or thread_id("job", jid)),
               app=app, user=str(spec.get("user", (apps.get(app) or {}).get("user", ""))),
               db=str(spec.get("db", (apps.get(app) or {}).get("db", doc.raw.get("business_db", "postgres")))),
               client=str(spec.get("client", "10.31.9.%d" % (60 + int(noise.unit("cl", jid) * 40)))),
               port=int(spec.get("port") or client_port("job", jid)),
               backend_start=doc.at(spec.get("backend_start", first - 30)), sql_id=int(spec["sql"]), first=first,
               every=float(timespec.duration(spec.get("every", "1h"))), until=doc.at(spec.get("until", "T+30d")),
               durations=tuple(float(x) for x in durs) if isinstance(durs, list) else (),
               dur_range=(float(durs["min"]), float(durs["max"])) if isinstance(durs, dict) and durs else None,
               wait=dict(spec.get("wait") or {}), mem_mb=float(spec.get("mem_mb", 8.0)),
               body=job_body.parse(spec, "作业 %s" % jid), per_run=_connect_mode(spec, jid))


def _connect_mode(spec: Mapping[str, Any], jid: str) -> bool:
    mode = str(spec.get("connect", "persistent"))
    if mode not in ("persistent", "per_run"):
        raise WorldError("作业 %s 的 connect 只能写 per_run(每次运行才连上来)或 persistent(默认,长连接):%r" % (jid, mode))
    fixed = [k for k in ("pid", "port", "backend_start") if k in spec]
    if mode == "per_run" and fixed:
        raise WorldError("作业 %s 写了 connect: per_run,每次运行都是新连接,pid / 端口 / 建连时刻按运行序号生成,"
                         "不能再写 %s" % (jid, "、".join(fixed)))
    return mode == "per_run"


def _background(spec: Mapping[str, Any], doc: WorldDoc, primary: str) -> Background:
    name = str(spec["name"])
    inst = str(spec.get("instance", primary))
    return Background(name=name, instance=inst, pid=int(spec.get("pid") or thread_id("bg", inst, name)),
                      app=str(spec.get("app", name)), user=str(spec.get("user", doc.raw.get("initial_user", "rdsAdmin"))),
                      db=str(spec.get("db", "postgres")), state=str(spec.get("state", "idle")),
                      query=str(spec.get("query", "")), wait_event=str(spec.get("wait_event", "none")),
                      since=doc.at(spec["since"]) if "since" in spec else doc.instance_start + 2 + noise.unit("bg", name) * 5)


@dataclass(frozen=True)
class Actors:
    explicit: Tuple[Explicit, ...]
    crowds: Tuple[Crowd, ...]
    jobs: Tuple[Job, ...]
    background: Tuple[Background, ...]
    relays: Tuple[relay_mod.Relay, ...] = ()        # 接力等锁(model/relay.py)

    def explicit_by_id(self, sid: str) -> Optional[Explicit]:
        return next((e for e in self.explicit if e.id == sid), None)


def build(doc: WorldDoc) -> Actors:
    apps = doc.section("apps") or {}
    primary = doc.primary().name
    standby_bg = [dict(b, instance=i.name) for i in doc.instances if i.is_standby
                  for b in doc.section("background") or [] if b.get("roles", "all") in ("all", "standby")]
    primary_bg = [b for b in doc.section("background") or [] if b.get("roles", "all") in ("all", "primary")]
    explicit = tuple(_explicit(s, doc, apps, primary) for s in doc.section("sessions") or [])
    return Actors(
        explicit=explicit,
        crowds=tuple(_crowd(s, doc, apps, primary) for s in doc.section("crowds") or []),
        jobs=tuple(_job(s, doc, apps, primary) for s in doc.section("jobs") or []),
        background=tuple(_background(b, doc, primary) for b in primary_bg + standby_bg),
        relays=relay_mod.parse(doc, [e.id for e in explicit]))
