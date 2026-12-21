"""连接池里的连接:按应用、按批次(cohort)编号的连接槽,任意时刻哪些槽在、各自什么时候建立。

世界文件写法(apps 一节):
  trade-svc:
    user: trade_user
    db: coredb
    pool_max: 300
    subnet: 10.31.12          # 应用主机网段(前三段),主机号从 .11 起
    hosts: 10
    conns: 168                # 连接数:常数 / 曲线;或者写 cohorts 分批
    cohorts:                  # 分批建立的连接(如发布时新实例整批建连、旧实例整批断开)
      - {name: old, count: [[D0 12:03:40, 168], [D0 12:03:40, 84], [D0 12:04:10, 84], [D0 12:04:10, 0]]}
      - {name: new, count: [[D0 12:02:05, 0], [D0 12:03:05, 1400]], mem_mb: 6.1}
    since: D-5 08:12:00       # 长连接的建立时刻(连接数从未掉下去过的槽);不写按实例启动后不久
    mem_mb: 5                 # 每个空闲连接的会话内存
    client: 127.0.0.1         # 可选(扩展 app_identity,默认关闭):全部连接固定用这个客户端地址(本机回环连上来的,
                              # 如自治事务另起的本地连接),写了就不按 subnet / hosts 编号;application_name 即应用名(键)
第 j 个槽在连接数 ≥ j+1 时存在;建立时刻 = 最近一次连接数从 j 以下涨到 j+1 的时刻(重建的连接是新线程号)。
"""
from __future__ import annotations

import math

from dataclasses import dataclass
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from .. import noise, series
from ..series import Curve
from ..world import WorldDoc, WorldError
from .session_types import client_port, host_ip, lw_thread_id, thread_id

EPS = 1e-9


@dataclass(frozen=True)
class Cohort:
    app: str
    name: str
    count: Curve
    since: float
    mem_mb: Curve
    min_idle: int = 10


@dataclass(frozen=True)
class App:
    name: str
    user: str
    db: str
    instance: str
    pool_max: int
    subnet: str
    hosts: int
    cohorts: Tuple[Cohort, ...]
    client: str = ""          # 扩展 app_identity:固定客户端地址;空 = 按 subnet / hosts 编号

    def conns(self, t: float) -> int:
        return sum(int(c.count.value(t) + EPS) for c in self.cohorts)


@dataclass(frozen=True)
class Slot:
    app: str
    cohort: str
    index: int
    pid: int
    lwtid: int
    since: float
    client_addr: str
    client_port: int
    mem_mb: float

    @property
    def key(self) -> str:
        return "pool:%s:%s:%d" % (self.app, self.cohort, self.index)


def rise_time(curve: Curve, level: float, t: float) -> Optional[float]:
    """曲线在 t 时刻 ≥ level 时,往回找最近一次涨到 level 的时刻;一直 ≥ level 返回 None;t 时刻 < level 返回 nan。"""
    if curve.value(t) + EPS < level:
        return float("nan")
    pts = curve.points
    cur = t
    k = max(i for i, p in enumerate(pts) if p[0] <= t) if t >= pts[0][0] else -1
    while k >= 0:
        tk, vk = pts[k]
        if curve.step:
            if vk + EPS < level:
                return pts[k + 1][0] if k + 1 < len(pts) else cur
        elif vk + EPS < level:
            t1, v1 = pts[k + 1] if k + 1 < len(pts) else (cur, curve.value(cur))
            return tk if v1 == vk else tk + (level - vk) / (v1 - vk) * (t1 - tk)
        cur, k = tk, k - 1
    return None


def _cohorts(app: str, spec: Mapping[str, Any], doc: WorldDoc, base_since: float) -> Tuple[Cohort, ...]:
    mem = series.parse(spec.get("mem_mb", 5.0), doc.question_clock)
    items = spec.get("cohorts")
    if not items:
        items = [{"name": "main", "count": spec.get("conns", 0)}]
    out = []
    for i, c in enumerate(items):
        since = doc.at(c["since"]) if "since" in c else base_since
        out.append(Cohort(app=app, name=str(c.get("name", "c%d" % i)), count=series.parse(c.get("count", 0), doc.question_clock),
                          since=since, mem_mb=series.parse(c["mem_mb"], doc.question_clock) if "mem_mb" in c else mem,
                          min_idle=int(c.get("min_idle", spec.get("min_idle", 10)))))
    return tuple(out)


def _app(name: str, spec: Mapping[str, Any], doc: WorldDoc, default_db: str) -> App:
    since = doc.at(spec["since"]) if "since" in spec else doc.instance_start + 120 + noise.unit("since", name) * 3600
    return App(name=name, user=str(spec.get("user", name.replace("-", "_"))), db=str(spec.get("db", default_db)),
               instance=str(spec.get("instance", doc.primary().name)), pool_max=int(spec.get("pool_max", 0)),
               subnet=str(spec.get("subnet", "10.31.%d" % (20 + int(noise.unit("subnet", name) * 60)))),
               hosts=max(1, int(spec.get("hosts", 4))), cohorts=_cohorts(name, spec, doc, since),
               client=str(spec.get("client") or ""))


def build(doc: WorldDoc, default_db: str) -> Tuple[App, ...]:
    apps = doc.section("apps") or {}
    if not isinstance(apps, dict):
        raise WorldError("apps 一节要写成「应用名: 设定」的映射")
    return tuple(_app(str(k), v or {}, doc, default_db) for k, v in apps.items())


def _slot_since(app: App, c: Cohort, j: int, t: float) -> Optional[float]:
    rise = rise_time(c.count, j + 1, t)
    if rise is not None and math.isnan(rise):      # nan:此刻这个槽不在
        return None
    if rise is not None:
        return rise
    # 一直在的长连接:最小空闲以内的随应用启动建立,其余在之后的负载高峰陆续建立
    spread = 0.0 if j < c.min_idle else noise.unit("grow", app.name, c.name, j) * max(0.0, -c.since) * 0.6
    return min(c.since + j * 0.021 + spread, t - 1.0)


def slots_at(app: App, t: float) -> List[Slot]:
    out = []
    for c in app.cohorts:
        n = int(c.count.value(t) + EPS)
        for j in range(n):
            since = _slot_since(app, c, j, t)
            if since is None:
                continue
            out.append(make_slot(app, c, j, since, t))
    return out


def make_slot(app: App, c: Cohort, j: int, since: float, t: float) -> Slot:
    bucket = round(since, 3)
    host = int(noise.unit("host", app.name, c.name, j) * app.hosts)
    return Slot(app=app.name, cohort=c.name, index=j, pid=thread_id(app.instance, app.name, c.name, j, bucket),
                lwtid=lw_thread_id(app.instance, app.name, c.name, j, bucket), since=since,
                client_addr=app.client or host_ip(app.subnet, host), client_port=client_port(app.name, c.name, j, bucket),
                mem_mb=noise.jitter(c.mem_mb.value(t), 0.18, "mem", app.name, c.name, j, bucket))


def slot(app: App, cohort: str, j: int, t: float) -> Optional[Slot]:
    """某个批次第 j 个槽此刻的样子(人群借用连接池的连接时用)。"""
    c = next((x for x in app.cohorts if x.name == cohort), None)
    if c is None or int(c.count.value(t) + EPS) <= j:
        return None
    since = _slot_since(app, c, j, t)
    return None if since is None else make_slot(app, c, j, since, t)


def find(apps: Sequence[App], name: str) -> Optional[App]:
    return next((a for a in apps if a.name == name), None)
