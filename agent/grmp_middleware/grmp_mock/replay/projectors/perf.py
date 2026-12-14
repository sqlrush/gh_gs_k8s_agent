"""实时性能视图(perf 家族):后台写、库级统计、时间模型、锁、内存、会话、表统计、等待事件、线程等待状态。

全部取此刻的 State,与别的家族同源:
- bgwriter / db_stat / table_stat 取核心 State.bgwriter / db_stat / table_stat(health、wdr、vacuum 用的同一份);
- instance_time 取 State.time_model(自实例启动的累计,微秒),wait_events 取 State.wait_totals,与 waitevent.*、
  health.live_waits 是同一组累计数(快照时刻取值相减就是窗口增量);
- locks / wait_status 与 lockwait.*、emergency.snapshot_capture 同一张锁图(model/realtime_locks.py);
- memory 与 gs_total_memory_detail 同一本账(model/memvac_mem.py);
- sessions 是 pg_stat_activity 里状态不是 idle 的会话(含 GRMP 自己这条 active 的查询)。
这几条没有基线录像,数值列照 SQL 的类型给:round(…, 2) 的 numeric 给 Decimal(渲染成两位小数),布尔给 bool。
"""
from __future__ import annotations

import decimal
import math
from typing import Optional

from ..model import realtime_locks as rl
from ..model import realtime_rows as rr
from ..model import memvac_mem
from ..model.realtime_stats import bgwriter_row, db_rows, live_tables, table_facts, wait_class
from . import _util as u
from . import projector

_CENT = decimal.Decimal("0.01")


def _pct(part: float, whole: float) -> Optional[decimal.Decimal]:
    """round(part*100.0/nullif(whole,0), 2):numeric 两位小数(四舍五入)。"""
    if not whole:
        return None
    return (decimal.Decimal(repr(float(part))) * 100 / decimal.Decimal(repr(float(whole)))).quantize(
        _CENT, rounding=decimal.ROUND_HALF_UP)


def _limit(params, default: int) -> int:
    return max(0, u.p_int(params, "limit", default))


@projector("perf.bgwriter")
def bgwriter(st, params):
    return [bgwriter_row(st)]


@projector("perf.db_stat")
def db_stat(st, params):
    rows = [dict(r, hit_ratio=_pct(r["blks_hit"], r["blks_hit"] + r["blks_read"])) for r in db_rows(st)]
    return sorted(rows, key=lambda r: (-r["xact_commit"], r["datname"]))


@projector("perf.instance_time")
def instance_time(st, params):
    # 累计计数器是截断的整数:逐项向下取整,与 waitevent.instance_time / 快照表同口径
    rows = [{"stat_name": k, "value": int(math.floor(v))} for k, v in st.time_model().items()]
    return sorted(rows, key=lambda r: (-r["value"], r["stat_name"]))


def _lock_row(st, r):
    v = r.session
    return {"locktype": r.lock.locktype, "mode": r.lock.mode, "granted": 1 if r.granted else 0,
            "pid": str(v.pid), "sessionid": str(v.sessionid), "relname": rl.relname(st, r.lock, st.db) or "-",
            "usename": v.user or "-"}


@projector("perf.locks")
def locks(st, params):
    rows = [_lock_row(st, r) for r in rl.pg_locks(st) + rl.self_catalog_rows(st)]
    rows.sort(key=lambda r: (r["granted"], r["locktype"]))      # 脚本只按 granted、locktype 排;稳定排序保留锁图的序
    return rows[:_limit(params, 200)]


@projector("perf.memory")
def memory(st, params):
    # 与 gs_total_memory_detail(memanalyze)同一本账:model/memvac_mem.detail_rows
    rows = [{"nodename": st.inst.node_name, "memorytype": k, "memorymbytes": v} for k, v in memvac_mem.detail_rows(st)]
    rows.sort(key=lambda r: -r["memorymbytes"])
    return rows[:_limit(params, 50)]


def _session_row(st, v, waiting):
    return {"sessionid": str(v.sessionid), "usename": v.user, "datname": v.db, "application_name": v.app,
            "state": v.state, "backend_start": rr.sec(st, v.backend_start), "query_start": rr.sec(st, v.query_start),
            "waiting": v.key in waiting, "query": rr.collapse(v.query, 120)}


@projector("perf.sessions")
def sessions(st, params):
    picked = [v for v in st.sessions if v.state != "idle"]
    picked.sort(key=lambda v: (v.query_start is None, v.query_start or 0.0, v.pid))
    waiting = {w.session.key for w in st.locks.waiting()}          # pg_stat_activity.waiting:在等锁
    return [_session_row(st, v, waiting) for v in picked[:_limit(params, 50)]]


def _table_row(st, tbl):
    f = table_facts(st, tbl)
    live, dead = f.stat.n_live_tup, f.stat.n_dead_tup
    return {"tbl": tbl.qualified, "seq_scan": int(f.stat.counters["seq_scan"]), "idx_scan": f.idx_scan,
            "n_live_tup": live, "n_dead_tup": dead, "dead_pct": _pct(dead, live + dead),
            "last_autovacuum": rr.sec(st, f.stat.last_autovacuum)}


@projector("perf.table_stat")
def table_stat(st, params):
    rows = [r for r in (_table_row(st, t) for t in live_tables(st)) if r["n_live_tup"] > 0]
    rows.sort(key=lambda r: (-r["n_dead_tup"], r["tbl"]))
    return rows[:_limit(params, 50)]


@projector("perf.wait_events")
def wait_events(st, params):
    rows = []
    for event, w in st.wait_totals().items():
        waits, total = int(w.count), int(w.time_us)                   # 计数器是整数,向下取整(同快照表)
        if waits <= 0:
            continue
        rows.append({"type": wait_class(event), "event": event, "wait": waits, "total_wait_time": total,
                     "avg_wait_time": total // waits, "max_wait_time": int(w.max_us)})
    rows.sort(key=lambda r: (-r["total_wait_time"], r["event"]))
    return rows[:_limit(params, 50)]


def _status_row(w):
    v = w.view
    return {"thread_name": v.app, "wait_status": w.status, "wait_event": w.event, "db_name": v.db,
            "sessionid": str(v.sessionid), "block_sessionid": None if w.block_sessionid is None else str(w.block_sessionid)}


@projector("perf.wait_status")
def wait_status(st, params):
    picked = [w for w in rl.wait_rows(st) if w.status != "none"]
    picked.sort(key=lambda w: (w.view.backend_start or 0.0, w.view.pid))
    return [_status_row(w) for w in picked[:_limit(params, 50)]]
