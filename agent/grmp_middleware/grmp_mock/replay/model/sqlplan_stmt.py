"""计划家族读语句统计与执行历史的几条脚本:取正文、此刻累计、快照趋势、按小时的执行历史、带计划的执行历史。

数据源与其他家族同一份,跨脚本对得上:
  - dbe_perf.statement:model/history_stmt.counters_at(每个 (语句, 执行用户) 一行自实例启动的累计;topsql / wdr 同源);
    max / min 单次耗时:负载曲线各段单次耗时的上下沿(最大约为均值的 1.8–2.2 倍、最小约 0.3–0.4 倍,确定性抖动)
    与此刻可见的执行历史、明确会话 / 作业逐次执行的耗时取极值。
  - statement_history:st.statement_history(保留期内、已结束);query 是归一后的正文(history_text.normalize_query),
    query_plan 走 sqlplan_engine.history_query_plan;db_time 取这次执行的耗时(与 wdr.plan_in_window 同口径)。
  - snapshot.snap_summary_statement:快照时刻的 counters_at(累计值,只增不减),快照时刻取 wdr 家族的写法。
schema_name 是会话的 search_path:应用在 apps 一节写了 search_path 用它,否则是默认的 "$user",public。
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .. import noise
from . import history_stmt as hs
from .history_text import normalize_query
from .sqlplan_engine import history_query_plan

DEFAULT_SEARCH_PATH = '"$user",public'
_PLAN_PAREN = re.compile(r"\((cost|actual)[^)]*\)")


def search_path(st, app: str) -> str:
    spec = (st.model.doc.section("apps") or {}).get(app) or {}
    return str(spec.get("search_path", DEFAULT_SEARCH_PATH)) if isinstance(spec, dict) else DEFAULT_SEARCH_PATH


def history_of(st, sid: int, since: Optional[float] = None) -> List[Any]:
    """unique_query_id = sid 的执行历史(保留期内、此刻可见),按开始时刻倒序。"""
    lo = st.t - st.retention.stmt_retention if since is None else since
    recs = [r for r in st.statement_history(lo, st.t) if hs.record_id(r) == sid and r.start >= lo]
    return sorted(recs, key=lambda r: (-r.start, r.pid))


def from_history(st, sid: int) -> List[Dict[str, Any]]:
    for rec in history_of(st, sid):
        query = normalize_query(rec.text)
        if not query.startswith("/* missing SQL statement"):
            return [{"schema_name": search_path(st, rec.app), "query": query}]
    return []


def counters(st, sid: int, t: Optional[float] = None) -> List[hs.StmtCounter]:
    return [c for c in hs.counters_at(st, t) if c.sql_id == sid]


def from_statement(st, sid: int) -> List[Dict[str, Any]]:
    for c in counters(st, sid):
        if c.query and c.query.strip():
            return [{"query": c.query, "user_name": c.user}]
    return []


def db_time_us(rec) -> int:
    return int(rec.duration_ms * 1000)


def round_half_up(x: float, nd: int) -> float:
    q = 10 ** nd
    return (int(abs(x) * q + 0.5) / q) * (1 if x >= 0 else -1)


# ---------------------------------------------------------------- 单次耗时极值

def _load_extremes(st, sql, t: float) -> List[float]:
    """负载各段单次耗时的上下沿;上沿不超过落执行历史的阈值(超过的那些次在执行历史里,由历史给)。"""
    thr = st.retention.stmt_threshold_ms
    out = []
    for seg in sql.segments:
        if seg.rate <= 0 or seg.t0 >= t or seg.t1 <= st.instance_start:
            continue
        ms = float(seg.per_call.get("ms", 0.0))
        if ms <= 0:
            continue
        if ms >= thr:                     # 整段每次都超阈值、都落执行历史:极值以历史为准,这里只给均值
            out.extend([ms, ms])
            continue
        u = noise.unit("elapse-spread", sql.id, round(seg.t0, 3))
        out.extend([min(ms * (1.8 + 0.4 * u), thr * 0.98), ms * (0.3 + 0.1 * u)])
    return out


def elapse_extremes(st, sid: int, t: float) -> Tuple[Optional[float], Optional[float]]:
    """自实例启动以来单次耗时的 (最大, 最小),毫秒。"""
    vals: List[float] = []
    sql = st.sql_by_id(sid)
    if sql is not None:
        vals.extend(_load_extremes(st, sql, t))
    vals.extend(r.duration_ms for r in st.executions(st.instance_start, t) if hs.record_id(r) == sid)
    vals.extend(r.duration_ms for r in history_of(st, sid) if r.finish <= t)
    vals = [v for v in vals if v > 0]
    return (max(vals), min(vals)) if vals else (None, None)


def stat_now(st, sid: int) -> List[Dict[str, Any]]:
    rows = counters(st, sid)
    if not rows:
        return [{k: None for k in ("calls", "total_ms", "avg_ms", "max_ms", "min_ms", "cpu_ms", "io_ms", "returned_rows")}]
    calls = sum(c.get("calls") for c in rows)
    total_us = sum(c.get("elapsed_us") for c in rows)
    hi, lo = elapse_extremes(st, sid, st.t)
    avg = total_us / 1000.0 / calls if calls else None
    if hi is not None and avg is not None:
        hi, lo = max(hi, avg), min(lo, avg)
    return [{"calls": calls, "total_ms": round_half_up(total_us / 1000.0, 1),
             "avg_ms": round_half_up(avg, 1) if avg is not None else None,
             "max_ms": round_half_up(hi, 1) if hi is not None else None,
             "min_ms": round_half_up(lo, 1) if lo is not None else None,
             "cpu_ms": round_half_up(sum(c.get("cpu_us") for c in rows) / 1000.0, 1),
             "io_ms": round_half_up(sum(c.get("io_us") for c in rows) / 1000.0, 1),
             "returned_rows": sum(c.get("rows") for c in rows)}]


# ---------------------------------------------------------------- 快照趋势、按小时的执行历史

def stat_trend(ws, st, sid: int, days: int) -> List[Dict[str, Any]]:
    """ws 是读快照表用的状态(备库上换成主库的世界)。"""
    lo = st.t - days * 86400.0
    out = []
    for snap in ws.snapshots():
        if snap.t < lo:
            continue
        rows = counters(ws, sid, snap.t)
        if rows:
            out.append({"snapshot_id": snap.id, "snap_ts": st.local(snap.t).replace(microsecond=0),
                        "calls": sum(c.get("calls") for c in rows), "total_us": sum(c.get("elapsed_us") for c in rows)})
    return out


def plan_sig(plan: str) -> Optional[str]:
    if not plan:
        return None
    body = re.sub(r"[0-9]", "", _PLAN_PAREN.sub("", plan))
    return hashlib.md5(body.encode("utf-8")).hexdigest()


def exec_history(st, sid: int, days: int) -> List[Dict[str, Any]]:
    lo = st.t - days * 86400.0
    hours: Dict[str, List[Any]] = {}
    for rec in history_of(st, sid, since=max(lo, st.t - st.retention.stmt_retention)):
        hours.setdefault(st.local(rec.start).replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M"),
                         []).append(rec)
    out, prev = [], None
    for hour in sorted(hours):
        recs = hours[hour]
        plan = ""
        for rec in sorted(recs, key=lambda r: -r.start):
            plan = history_query_plan(st, rec)
            if plan:
                break
        sig = plan_sig(plan)
        times = [db_time_us(r) for r in recs]
        show = prev is None or (sig is not None and prev != sig)
        out.append({"hour": hour, "runs": len(recs), "avg_ms": round_half_up(sum(times) / len(times) / 1000.0, 1),
                    "max_ms": round_half_up(max(times) / 1000.0, 1), "plan_sig": sig,
                    "query_plan": (plan or None) if show else None})
        prev = sig
    return out


def plan_from_history(st, sid: int, limit: int = 8) -> List[Dict[str, Any]]:
    out = []
    for rec in history_of(st, sid):
        plan = history_query_plan(st, rec)
        if not plan:
            continue
        returned, fetched = tuple_counts(st, rec)
        out.append({"db_name": rec.db, "schema_name": search_path(st, rec.app), "query": normalize_query(rec.text),
                    "start_time": st.local(rec.start).strftime("%Y-%m-%d %H:%M:%S.%f"),
                    "db_time_ms": round_half_up(db_time_us(rec) / 1000.0, 1),
                    "elapsed_ms": round_half_up(rec.duration_ms, 3), "n_returned_rows": int(rec.rows),
                    "n_tuples_returned": returned, "n_tuples_fetched": fetched, "query_plan": plan})
        if len(out) >= limit:
            break
    return out


def tuple_counts(st, rec) -> Tuple[int, int]:
    """这次执行扫描读到的元组:顺序扫描读出的算 returned,索引回表取到的算 fetched(取自计划的实际行数与过滤行数)。"""
    from .sqlplan_engine import history_annotated
    root = history_annotated(st, rec)
    if root is None:
        return 0, 0
    returned = fetched = 0.0
    stack = [root]
    while stack:
        an = stack.pop()
        stack.extend(an.children)
        a, kind = an.actual, an.node.kind
        if a is None:
            continue
        seen = (a.rows + a.removed) * a.loops
        if "Seq Scan" in kind:
            returned += seen
        elif "Index" in kind and "Bitmap Index" not in kind or "Bitmap Heap" in kind:
            fetched += seen
            returned += seen
    return int(returned), int(fetched)
