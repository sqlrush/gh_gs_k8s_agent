"""健康检查 · 写入与语句:health.table_writes、write_sql、write_sessions、xlog_by_session、slow_sql。

- table_writes:按表写入(model/health_stmt.table_writes = 核心 st.table_counters,已含明确会话 / 定时作业执行完的语句),
  大字段写入按 health.toast_rows_per_insert 折成 TOAST 行;按最近一次写入时刻倒序。
- write_sql / slow_sql:语句级累计(model/health_stmt.statement_totals = 核心 st.sql_cum + 负载外的逐次执行,自实例启动)。
- write_sessions / xlog_by_session:此刻的会话(st.sessions);xlog_quantity = 当前事务里已执行部分的日志量。
"""
from __future__ import annotations

import re
from typing import Optional

from .. import sqltext
from ..model import health_cfg as hc
from ..model import health_stmt as hs
from . import _util as u
from . import projector

_WRITE_HEADS = ("insert", "update", "delete", "merge", "copy", "call")
_WAL_PER_ROW = 260.0      # 没写 wal_bytes 的写语句:每写一行约这么多日志(堆元组 + 索引项,不含整页镜像)


def _toast_rows(st, tw) -> Optional[dict]:
    ratio = hc.of(st).toast_ratio.get(tw.table.lower(), 0.0)
    table = st.model.catalog.table(tw.table)
    if ratio <= 0 or table is None or table.toast.value(st.t) <= 0:
        return None
    ins = hc.counter((tw.ins + tw.upd) * ratio)
    dele = hc.counter(tw.dele * ratio)
    if ins + dele <= 0:
        return None
    return {"schema": table.schema, "table": table.name, "is_toast": 1, "n_tup_ins": ins, "n_tup_upd": 0,
            "n_tup_del": dele, "toast_bytes": int(table.toast.value(st.t))}


@projector("health.table_writes")
def table_writes(st, params):
    limit = u.p_int(params, "limit", 50)
    keyed = []
    for tw in hs.tables_written(st, st.model.catalog.tables_in(st.db)):
        if tw.total < 0.5:
            continue
        schema, name = tw.table.split(".", 1)
        row = {"schema": schema, "table": name, "is_toast": 0, "n_tup_ins": hc.counter(tw.ins),
               "n_tup_upd": hc.counter(tw.upd), "n_tup_del": hc.counter(tw.dele), "toast_bytes": None}
        order = -(tw.last_change if tw.last_change is not None else -1e18)
        keyed.append(((order, tw.table, 0), row))
        toast = _toast_rows(st, tw)
        if toast is not None:
            keyed.append(((order, tw.table, 1), toast))
    return [r for _k, r in sorted(keyed, key=lambda x: x[0])][:max(0, limit)]


@projector("health.write_sql")
def write_sql(st, params):
    limit = u.p_int(params, "limit", 50)
    rows = [x for x in hs.statement_totals(st) if x.written >= 0.5]
    rows.sort(key=lambda x: (-x.written, x.sql_id))
    return [{"unique_sql_id": x.sql_id, "query": re.sub(r"\s+", " ", sqltext.strip_leading_comments(x.text))[:80],
             "calls": hc.counter(x.calls), "rows_written": hc.counter(x.written),
             "total_sec": round(hc.counter(x.elapsed_ms * 1000.0) / 1e6, 2)} for x in rows[:max(0, limit)]]


@projector("health.slow_sql")
def slow_sql(st, params):
    """平均耗时(微秒总耗时 ÷ 次数,openGauss 里整数相除得小数)超过阈值的语句。"""
    threshold = u.p_float(params, "threshold_ms", 500.0)
    limit = u.p_int(params, "limit", 50)
    rows = []
    for x in hs.statement_totals(st):
        total_us = hc.counter(x.elapsed_ms * 1000.0)
        calls = hc.counter(x.calls)
        if calls <= 0 or total_us / calls / 1000.0 <= threshold:
            continue
        rows.append((total_us / calls, x, total_us, calls))
    rows.sort(key=lambda r: (-r[0], r[1].sql_id))
    return [{"unique_sql_id": x.sql_id, "query": re.sub(r"\s+", " ", x.text)[:180], "calls": calls,
             "avg_ms": round(avg_us / 1000.0, 2), "total_sec": round(total_us / 1e6, 2),
             "cpu_sec": round(hc.counter(x.cpu_ms * 1000.0) / 1e6, 2), "rows": hc.counter(x.rows), "user_name": x.user}
            for avg_us, x, total_us, calls in rows[:max(0, limit)]]


def _is_write(query: str) -> bool:
    return query.lstrip().lower().startswith(_WRITE_HEADS)


@projector("health.write_sessions")
def write_sessions(st, params):
    limit = u.p_int(params, "limit", 50)
    now = hc.now_t(st)
    me = st.self_view.pid
    hits = [v for v in st.sessions if v.state == "active" and v.pid != me and _is_write(v.query or "")]
    hits.sort(key=lambda v: (v.query_start if v.query_start is not None else 1e18, v.pid))
    return [{"sessionid": v.sessionid, "pid": v.pid, "usename": v.user, "application_name": v.app,
             "query_age_s": None if v.query_start is None else round(now - v.query_start, 6),
             "unique_sql_id": v.sql_id or 0, "query": (v.query or "")[:120]} for v in hits[:max(0, limit)]]


def _wal_per_call(st, sql_id: int, t: float) -> float:
    sql = st.model.workload.by_id(sql_id) if sql_id else None
    if sql is None:
        return 0.0
    own = sql.per_call(t, "wal_bytes") if sql.segments else 0.0
    if own > 0:
        return own
    if sql.kind in ("insert", "update", "delete"):
        return max(1.0, sum(hs.write_per_call(sql, t))) * _WAL_PER_ROW
    return 0.0


def _running_fraction(st, v, sql_id: int) -> float:
    """执行中的语句已经完成的比例(按单次耗时或作业这一次的时长)。"""
    if v.query_start is None:
        return 0.0
    elapsed = max(0.0, st.t - v.query_start)
    job_id = v.tags.get("job") if v.tags else None
    if job_id:
        job = next((j for j in st.model.actors.jobs if j.id == job_id), None)
        runs = job.runs_between(st.t, st.t) if job else []
        cur = next(((s, e) for _i, s, e in runs if s <= st.t < e), None)
        if cur:
            return min(1.0, (st.t - cur[0]) / max(1e-6, cur[1] - cur[0]))
    sql = st.model.workload.by_id(sql_id) if sql_id else None
    per_ms = sql.per_call(st.t, "ms") if sql is not None and sql.segments else 0.0
    return 1.0 if per_ms <= 0 else min(1.0, elapsed * 1000.0 / per_ms)


def _explicit_done(st, v) -> float:
    """明确会话当前事务里已经执行完的步骤写下的日志。"""
    exp = st.model.actors.explicit_by_id(str(v.tags.get("id", ""))) if v.tags else None
    if exp is None or v.xact_start is None:
        return 0.0
    return sum(_wal_per_call(st, s.sql_id, s.at) for s in exp.steps
               if s.sql_id and s.end is not None and v.xact_start <= s.at and s.end <= st.t)


def xlog_quantity(st, v) -> int:
    if v.kind in ("background", "self") or v.xact_start is None:
        return 0
    done = _explicit_done(st, v) if v.kind == "explicit" else 0.0
    running = 0.0
    if v.state == "active" and v.lock_wait is None and v.sql_id:
        running = _wal_per_call(st, v.sql_id, st.t) * _running_fraction(st, v, v.sql_id)
    return hc.counter(done + running)


@projector("health.xlog_by_session")
def xlog_by_session(st, params):
    limit = u.p_int(params, "limit", 50)
    me = st.self_view.pid
    rows = [(xlog_quantity(st, v), v) for v in st.sessions if v.pid != me]
    rows = sorted(((q, v) for q, v in rows if q > 0), key=lambda x: (-x[0], x[1].pid))
    return [{"sessionid": v.sessionid, "pid": v.pid, "usename": v.user, "application_name": v.app, "state": v.state,
             "xlog_quantity": q, "unique_sql_id": v.sql_id or 0, "query": (v.query or "")[:120]}
            for q, v in rows[:max(0, limit)]]
