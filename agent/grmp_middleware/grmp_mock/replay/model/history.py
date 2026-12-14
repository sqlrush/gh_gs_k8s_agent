"""历史留存:活跃会话样本(gs_asp)、语句执行历史(statement_history)、WDR 快照。

只有落在采样点上、在保留期内、且不晚于此刻的才查得到;比采样间隔短的事件天然漏掉。
留存参数(history 一节,统一环境给默认):
  asp:       {interval: 10, retention: 2d}
  statement: {threshold_ms: 1000, retention: 7d}
  wdr:       {interval: 1h, offset: 2, retention: 8d, anchor: {at: "D0 01:00:02", id: 9120}}
快照落在剧本钟点的整点(加 offset 秒)上,编号连续;锚点给定某个整点快照的编号,其余按小时推。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any, Iterator, List, Mapping, Optional, Sequence, Tuple

from .. import noise, timespec
from ..world import WorldDoc
from . import job_body
from .actors import Actors
from .load import Sql, Workload


@dataclass(frozen=True)
class Retention:
    asp_interval: float
    asp_retention: float
    stmt_threshold_ms: float
    stmt_retention: float
    wdr_interval: float
    wdr_offset: float
    wdr_retention: float
    wdr_anchor_t: float
    wdr_anchor_id: int
    asp_offset: float = 0.0                 # 落表样本在采样周期里的秒位(如每 10 秒的第 8 秒)


def retention(doc: WorldDoc) -> Retention:
    h = doc.section("history") or {}
    asp, stmt, wdr = h.get("asp") or {}, h.get("statement") or {}, h.get("wdr") or {}
    interval = timespec.duration(wdr.get("interval", "1h"))
    offset = float(wdr.get("offset", 2))
    anchor = wdr.get("anchor") or {}
    if anchor:
        anchor_t, anchor_id = doc.at(anchor["at"]), int(anchor["id"])
    else:
        # 没给锚点:T 之前最近的整点快照编为 9000 + 自启动以来的小时数(看着像跑了一段时间的实例)
        anchor_t = _last_slot(0.0, doc.hour_phase, interval, offset)
        anchor_id = 9000 + int(max(0.0, anchor_t - doc.instance_start) // interval)
    return Retention(asp_interval=float(asp.get("interval", 10)), asp_retention=timespec.duration(asp.get("retention", "2d")),
                     stmt_threshold_ms=float(stmt.get("threshold_ms", 1000)),
                     stmt_retention=timespec.duration(stmt.get("retention", "7d")), wdr_interval=interval,
                     wdr_offset=offset, wdr_retention=timespec.duration(wdr.get("retention", "8d")),
                     wdr_anchor_t=anchor_t, wdr_anchor_id=anchor_id, asp_offset=float(asp.get("offset", 0)))


def _last_slot(t: float, phase: float, interval: float, offset: float) -> float:
    k = math.floor((t - phase - offset) / interval)
    return phase + offset + k * interval


@dataclass(frozen=True)
class Snapshot:
    id: int
    t: float          # 快照时刻(场景秒)
    end_t: float      # 快照写完的时刻(快照本身耗时几秒)


def snapshots(ret: Retention, now: float, instance_start: float) -> List[Snapshot]:
    """此刻可见的 WDR 快照,按编号升序。"""
    first_t = max(now - ret.wdr_retention, instance_start + 60)
    k_lo = math.ceil((first_t - ret.wdr_anchor_t) / ret.wdr_interval)
    k_hi = math.floor((now - ret.wdr_anchor_t) / ret.wdr_interval)
    out = []
    for k in range(k_lo, k_hi + 1):
        t = ret.wdr_anchor_t + k * ret.wdr_interval
        dur = 1.2 + noise.unit("snapdur", k) * 2.5
        if t + dur <= now:
            out.append(Snapshot(id=ret.wdr_anchor_id + k, t=t, end_t=t + dur))
    return out


def asp_times(ret: Retention, phase: float, a: float, b: float, now: float) -> List[float]:
    """[a, b] 内此刻可见的 gs_asp 落表样本时刻。"""
    lo = max(a, now - ret.asp_retention)
    hi = min(b, now - 0.5)
    if hi < lo:
        return []
    step = ret.asp_interval
    base = phase + ret.asp_offset
    k0 = math.ceil((lo - base) / step)
    k1 = math.floor((hi - base) / step)
    return [base + k * step for k in range(k0, k1 + 1)]


@dataclass(frozen=True)
class StmtRecord:
    sql_id: int
    text: str
    app: str
    user: str
    db: str
    pid: int
    client: str
    start: float
    finish: float
    cpu_ms: float
    io_ms: float
    lock_ms: float
    lwlock_ms: float
    rows: float
    blks_read: float
    blks_hit: float
    mem_mb: float
    source: str
    extra: Mapping[str, Any] = field(default_factory=dict)

    @property
    def duration_ms(self) -> float:
        return (self.finish - self.start) * 1000.0


def _bucket_records(sql: Sql, spec, b0: float, width: float, pick_pid) -> List[StmtRecord]:
    rate = spec.per_hour * width / 3600.0
    n = noise.poisson_round(rate, "slow", sql.id, round(b0, 3))
    out = []
    for i in range(n):
        start = b0 + noise.unit("slowst", sql.id, b0, i) * width
        dur = (spec.ms_min + noise.unit("slowdur", sql.id, b0, i) * (spec.ms_max - spec.ms_min)) / 1000.0
        ms = max(sql.per_call(start, "ms"), 1e-6)
        share = lambda k: sql.per_call(start, k) / ms * dur * 1000.0  # noqa: E731
        pid, client = pick_pid(sql, start, i)
        out.append(StmtRecord(sql_id=sql.id, text=sql.text, app=sql.app, user=sql.user, db=sql.db, pid=pid, client=client,
                              start=start, finish=start + dur, cpu_ms=share("cpu_ms"), io_ms=share("io_ms"),
                              lock_ms=share("lock_ms"), lwlock_ms=share("lwlock_ms"), rows=sql.per_call(start, "rows"),
                              blks_read=sql.per_call(start, "blks_read") * dur * 1000.0 / ms,
                              blks_hit=sql.per_call(start, "blks_hit") * dur * 1000.0 / ms,
                              mem_mb=sql.per_call(start, "mem_mb"), source="load"))
    return out


def slow_records(workload: Workload, instance: str, a: float, b: float, phase: float, pick_pid) -> List[StmtRecord]:
    """各 SQL「超过阈值的那部分」在 [a, b) 内结束的记录。按 10 分钟桶确定性生成。"""
    width = 600.0
    out: List[StmtRecord] = []
    for sql in workload.on(instance):
        for spec in sql.slow:
            lo, hi = max(a - 3600, spec.t0), min(b, spec.t1)
            if hi <= lo or spec.per_hour <= 0:
                continue
            k = math.floor((lo - phase) / width)
            while phase + k * width < hi:
                b0 = phase + k * width
                out.extend(r for r in _bucket_records(sql, spec, b0, width, pick_pid) if a <= r.finish < b
                           and spec.t0 <= r.start < spec.t1)
                k += 1
    return out


def actor_records(actors: Actors, workload: Workload, instance: str, a: float, b: float,
                  threshold_ms: float, sql_text) -> List[StmtRecord]:
    """明确会话与定时作业里执行完、超过阈值的语句。带 body 的作业:内层各步 + 标成过程外壳的顶层 CALL(model/job_body.py);
    明确会话写了 shell: true 的步骤同样标成过程外壳(内层由 SQL 负载给出)。"""
    out: List[StmtRecord] = []
    for exp in actors.explicit:
        if exp.instance != instance:
            continue
        for st in exp.steps:
            if st.end is None or not (st.sql_id or st.text) or not (a <= st.end < b):
                continue
            if (st.end - st.at) * 1000.0 >= threshold_ms:
                mem = max(0.0, st.mem_peak(st.end) - exp.mem_mb) if st.mem_mb is not None else None
                rec = _record(workload, st.sql_id, st.text or sql_text(st.sql_id), exp.app, exp.user, exp.db,
                              exp.pid, exp.client, st.at, st.end, "explicit", st.wait, mem)
                out.append(replace(rec, extra={job_body.SHELL_KEY: True}) if st.shell else rec)
    for job in actors.jobs:
        if job.instance != instance:
            continue
        for i, s, e in job.runs_between(a, b):
            if job.body:
                out.extend(job_body.run_records(job, i, s, e, workload, a, b, threshold_ms, sql_text, _record))
            elif a <= e < b and (e - s) * 1000.0 >= threshold_ms:
                out.append(_record(workload, job.sql_id, sql_text(job.sql_id), job.app, job.user, job.db, job.pid_of(i),
                                   job.client, s, e, "job", job.wait))
    return out


def _record(workload: Workload, sql_id: int, text: str, app: str, user: str, db: str, pid: int, client: str,
            start: float, end: float, source: str, wait: Mapping[str, Any],
            mem_mb: Optional[float] = None) -> StmtRecord:
    """一次执行的记录。mem_mb 给了就用(明确会话的步骤写了 mem_mb:取超出会话基线的部分),否则取同 id SQL 的单次值。"""
    dur_ms = (end - start) * 1000.0
    sql = workload.by_id(sql_id) if sql_id else None
    mix = dict((wait or {}).get("mix") or {})
    io_share = float(mix.get("DataFileRead", 0.0)) / max(sum(float(v) for v in mix.values()), 1e-9) if mix else 0.0
    lock_ms = dur_ms if isinstance((wait or {}).get("lock"), dict) else 0.0
    cpu_ms = max(0.0, dur_ms - lock_ms) * (1.0 - io_share)
    per = (lambda k: sql.per_call(start, k)) if sql else (lambda k: 0.0)
    return StmtRecord(sql_id=sql_id, text=text, app=app, user=user, db=db, pid=pid, client=client, start=start, finish=end,
                      cpu_ms=cpu_ms, io_ms=max(0.0, dur_ms - lock_ms) * io_share, lock_ms=lock_ms, lwlock_ms=0.0,
                      rows=per("rows"), blks_read=per("blks_read"), blks_hit=per("blks_hit"),
                      mem_mb=per("mem_mb") if mem_mb is None else mem_mb,
                      source=source)


_RECORD_FIELDS = {"cpu_ms": "cpu_ms", "io_ms": "io_ms", "lock_ms": "lock_ms", "lwlock_ms": "lwlock_ms", "rows": "rows",
                  "blks_read": "blks_read", "blks_hit": "blks_hit", "mem_mb": "mem_mb"}


def record_value(rec: StmtRecord, key: str, workload: Workload) -> float:
    """一次执行对语句级累计的贡献:calls 计 1、ms 计时长,分项取记录,其余取同 id SQL 的单次值。"""
    if key == "calls":
        return 1.0
    if key == "ms":
        return (rec.finish - rec.start) * 1000.0
    if key in _RECORD_FIELDS:
        return float(getattr(rec, _RECORD_FIELDS[key]))
    sql = workload.by_id(rec.sql_id) if rec.sql_id else None
    return sql.per_call(rec.start, key) if sql else 0.0
