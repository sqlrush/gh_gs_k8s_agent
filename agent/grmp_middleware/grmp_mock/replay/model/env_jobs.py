"""库内定时作业(pg_catalog.pg_job):作业定义、上一次 / 下一次运行、运行状态与失败计数。

世界文件写法(scheduled_jobs 一节,实体列表按 name 合并;统一环境默认值见 _base/env.yaml):
  scheduled_jobs:
    - name: job_nightly_analyze            # pg_job.job_name
      id: 12731                            # job_id(可选;不写按名字确定性给一个 1–32767 的号)
      user: dba_job                        # log_user / priv_user
      db: coredb                           # dbname
      what: "call ops.p_nightly_analyze();"
      first: D-1 02:00:00                  # 任意一次运行的开始时刻(锚点),按 every 往前往后推
      clock: "02:00:00"                    # 或只写每天的钟点(锚点取提问当天这个钟点;两者都写以 first 为准)
      every: 1d                            # 运行周期
      duration: 867s                       # 每次耗时;或 durations: [..](按次序循环)/ {min: 840, max: 900}
      runs:                                # 个别几次的实际起止(替换开始时刻相差不到半个周期的那次推算)
        - {start: D0 02:00:00, end: D0 02:14:27}
        - {start: D-3 02:00:00, end: D-3 02:00:09, ok: false}   # 失败的一次
      interval: "sysdate + 1"              # pg_job.interval 原文;不写按 every 生成 sysdate + N 的写法
      since: D-300 10:00:00                # 作业建立时刻(start_date);不写取实例启动前一段时间
      enabled: true                        # false = 已停用(job_status d)
      session_memory: {...}                # 可选(扩展 job_session_memory,默认关闭):运行会话的内存曲线与上下文,见 model/job_memory.py
世界没给 question_clock 时 clock 按「提问时刻是正午 12:00」换算(与整点相位为 0 一致)。
时刻按剧本钟点写,但回放的数据库时间是真实钟点(只保留时长与先后),所以 interval 不要写死钟点
(trunc(sysdate)+2/24 这种),用 sysdate + N 的相对写法,与推算出来的运行时刻才对得上。
pg_job 是共享系统表,随复制同步:备库上看到的与主库一样(作业只在主库上跑)。(待核实)
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, List, Mapping, Optional, Tuple

from .. import noise, timespec
from ..world import WorldError
from . import job_memory

# 停用作业的 next_run_date 在 openGauss 里是 4000-01-01(待核实)
DISABLED_NEXT_TEXT = "4000-01-01 00:00:00"
NOON = 12 * 3600.0           # 没有题面钟点时,把提问时刻当作正午


@dataclass(frozen=True)
class Run:
    start: float
    end: float
    ok: bool = True


@dataclass(frozen=True)
class JobDef:
    name: str
    job_id: int
    user: str
    db: str
    what: str
    first: float
    every: float
    durations: Tuple[float, ...]
    dur_range: Optional[Tuple[float, float]]
    explicit: Tuple[Run, ...]
    interval_expr: str
    since: float
    enabled: bool
    mem: Optional[job_memory.JobMem] = None     # 扩展 job_session_memory;None = 原来的固定常驻内存

    def periodic(self, i: int) -> Run:
        start = self.first + i * self.every
        if self.durations:
            dur = self.durations[i % len(self.durations)]
        else:
            lo, hi = self.dur_range or (1.0, 1.0)
            dur = lo + noise.unit("pgjobdur", self.name, i) * (hi - lo)
        return Run(start, start + dur, True)

    def run(self, i: int) -> Run:
        """第 i 次运行(i 可为负);有实际起止记录的用记录。"""
        base = self.periodic(i)
        for r in self.explicit:
            if abs(r.start - base.start) < self.every / 2.0:
                return r
        return base

    def index_at(self, t: float) -> int:
        """开始时刻 ≤ t 的最后一次的序号。"""
        return int(math.floor((t - self.first) / self.every + 1e-9))


@dataclass(frozen=True)
class JobState:
    job: JobDef
    status: str                    # r 运行中 / s 上次成功 / f 上次失败 / d 停用
    last: Optional[Run]            # 上一次已结束的运行
    running: Optional[Run]
    next_start: Optional[float]
    failure_count: int


def _interval_text(every: float) -> str:
    if every % 86400 == 0:
        return "sysdate + %d" % int(every // 86400)
    if every % 3600 == 0:
        return "sysdate + %d/24" % int(every // 3600)
    return "sysdate + %d/1440" % max(1, int(round(every / 60.0)))


def _durations(spec: Mapping[str, Any]) -> Tuple[Tuple[float, ...], Optional[Tuple[float, float]]]:
    if "duration" in spec:
        return (timespec.duration(spec["duration"]),), None
    raw = spec.get("durations")
    if isinstance(raw, list) and raw:
        return tuple(timespec.duration(x) for x in raw), None
    if isinstance(raw, dict) and raw:
        return (), (float(raw["min"]), float(raw["max"]))
    return (), (1.2, 3.8)


def _anchor(doc, spec: Mapping[str, Any], name: str) -> float:
    """锚点:first 优先;只写了 clock 的取提问当天那个钟点。"""
    if "first" in spec:
        return doc.at(spec["first"])
    if "clock" not in spec:
        raise WorldError("作业 %s 要写 first 或 clock" % name)
    clock = str(spec["clock"])
    if doc.question_clock:
        return doc.at("D0 %s" % clock)
    return timespec.clock_seconds(clock) - NOON


def _job(doc, spec: Mapping[str, Any]) -> JobDef:
    try:
        name = str(spec["name"])
    except KeyError as exc:
        raise WorldError("scheduled_jobs 的元素缺字段 name:%r" % (dict(spec),)) from exc
    first = _anchor(doc, spec, name)
    every = timespec.duration(spec.get("every", "1d"))
    if every <= 0:
        raise WorldError("作业 %s 的 every 必须大于 0" % name)
    durs, rng = _durations(spec)
    runs = tuple(Run(doc.at(r["start"]), doc.at(r["end"]), bool(r.get("ok", True))) for r in spec.get("runs") or [])
    since = doc.at(spec["since"]) if "since" in spec else doc.instance_start - 86400 * (90 + noise.unit("jobsince", name) * 200)
    return JobDef(name=name, job_id=int(spec.get("id") or 1 + int(noise.unit("jobid", name) * 32766)),
                  user=str(spec.get("user", "dba_job")), db=str(spec.get("db", doc.raw.get("business_db", "postgres"))),
                  what=str(spec.get("what", "")), first=first, every=every, durations=durs, dur_range=rng,
                  explicit=runs, interval_expr=str(spec.get("interval") or _interval_text(every)), since=since,
                  enabled=bool(spec.get("enabled", True)), mem=job_memory.parse(doc, spec.get(job_memory.KEY), name))


def jobs(doc) -> List[JobDef]:
    return [_job(doc, s) for s in doc.raw.get("scheduled_jobs") or []]


def _consecutive_failures(job: JobDef, k: int, floor: float) -> int:
    n = 0
    while k >= -10000:
        r = job.run(k)
        if r.start < floor or r.ok:
            break
        n, k = n + 1, k - 1
    return n


def running_run(job: JobDef, t: float) -> Optional[Run]:
    """t 时刻正在跑的那一次(停用、未建立、不在运行中都返回 None);env.scheduled_jobs 与作业会话共用。"""
    if not job.enabled or t < job.since:
        return None
    cur = job.run(job.index_at(t))
    return cur if cur.start <= t < cur.end and cur.start >= job.since else None


def state_at(job: JobDef, t: float) -> Optional[JobState]:
    """t 时刻这条作业的状态;作业还没建立返回 None。"""
    if t < job.since:
        return None
    k = job.index_at(t)
    cur = job.run(k)
    if cur.start > t:                        # 实际记录比推算晚开始:这一次还没开始
        running, k_done, nxt = None, k - 1, cur.start
    else:
        running = running_run(job, t)
        k_done = k - 1 if t < cur.end else k
        nxt = job.run(k + 1).start
    last = job.run(k_done)
    last = last if last.start >= job.since and last.end <= t else None
    fails = _consecutive_failures(job, k_done, job.since) if last is not None else 0
    if not job.enabled:
        return JobState(job, "d", last, None, None, fails)
    status = "r" if running else ("f" if last is not None and not last.ok else "s")
    return JobState(job, status, last, running, max(nxt, job.since), fails)
