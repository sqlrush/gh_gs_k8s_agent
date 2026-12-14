"""健康检查 · 累计计数器:health.live_counters、snap_counters、live_waits、snap_waits、stats_window、bgwriter。

live_* 与 snap_* 键一一对应,同一组函数分别在此刻与快照时刻求值,所以「快照到此刻」的差 = 这段时间的负载,
且只增不减。DB time / CPU time 来自 st.time_model(自实例启动);提交、回滚、死锁、临时溢出、读块是 st.db_stat
各库之和(自统计重置);等待事件来自 st.wait_totals(自实例启动);检查点来自 st.bgwriter。

快照落在主库的 snapshot schema 里,随物理复制到备库:备库上查 snap_* 看到的是主库的快照(待核实)。
"""
from __future__ import annotations

import datetime as _dt
from typing import Dict, List, Tuple

from ..model import health_cfg as hc
from ..model.session_types import STATUS_KIND, wait_for_event
from ..state import State
from . import _util as u
from . import projector

_IDLE_CLASSES = frozenset({STATUS_KIND, "NONE", ""})
COUNTER_KEYS = ("db_time_us", "cpu_time_us", "xact_commit", "xact_rollback", "deadlocks", "temp_bytes", "blks_read",
                "blks_hit", "ckpt_timed", "ckpt_req")


def _sec(dt: _dt.datetime) -> _dt.datetime:
    """to_char(…, 'YYYY-MM-DD HH24:MI:SS'):截到秒。"""
    return dt.replace(microsecond=0)


def primary_state(st) -> State:
    """同一时刻、主库实例上的 State(备库读快照表时用)。"""
    if not st.is_standby:
        return st
    return State(st.model, st.model.doc.primary().name, st.t, st.db, st.local, st.script_sql)


def counter_items(st, t: float) -> List[Tuple[str, int]]:
    """live_counters 与 snap_counters 共有的十项,按脚本里的顺序。"""
    tm = st.time_model(t)
    timed, req = hc.checkpoints(st, t)
    vals = dict(hc.instance_counters(st, t), db_time_us=hc.counter(tm["DB_TIME"]),
                cpu_time_us=hc.counter(tm["CPU_TIME"]), ckpt_timed=timed, ckpt_req=req)
    return [(k, vals[k]) for k in COUNTER_KEYS]


@projector("health.live_counters")
def live_counters(st, params):
    head = [("now", _sec(st.local(hc.now_t(st)))), ("postmaster_start", _sec(st.local(st.instance_start))),
            ("stats_reset", _sec(st.local(st.stats_reset)))]
    return [{"item": k, "value": v} for k, v in head + counter_items(st, st.t)]


@projector("health.snap_counters")
def snap_counters(st, params):
    """快照不存在时,snap_at 为空、各项按 COALESCE 给 0(与真库一致)。"""
    pst = primary_state(st)
    snap = pst.snapshot(u.p_int(params, "snap", -1))
    if snap is None:
        return [{"item": "snap_at", "value": None}] + [{"item": k, "value": 0} for k in COUNTER_KEYS]
    rows = [{"item": "snap_at", "value": _sec(pst.local(snap.t))}]
    return rows + [{"item": k, "value": v} for k, v in counter_items(pst, snap.t)]


def wait_class(event: str) -> str:
    """事件名 → 等待类(dbe_perf.global_wait_events.type)。"""
    return wait_for_event(event).event_type or STATUS_KIND


def wait_rows(st, t: float) -> List[Dict]:
    """去掉 STATUS / NONE 类、次数为 0 的事件;按类与事件名排(GROUP BY 无序,这里给确定的序)。"""
    out = []
    for event, w in st.wait_totals(t).items():
        cls = wait_class(event)
        waits = hc.counter(w.count)
        if cls.upper() in _IDLE_CLASSES or waits <= 0:
            continue
        out.append({"wait_class": cls, "event": event, "waits": waits, "wait_us": hc.counter(w.time_us)})
    return sorted(out, key=lambda r: (r["wait_class"], r["event"]))


@projector("health.live_waits")
def live_waits(st, params):
    return wait_rows(st, st.t)


@projector("health.snap_waits")
def snap_waits(st, params):
    pst = primary_state(st)
    snap = pst.snapshot(u.p_int(params, "snap", -1))
    return [] if snap is None else wait_rows(pst, snap.t)


@projector("health.stats_window")
def stats_window(st, params):
    return [{"stats_reset": _sec(st.local(st.stats_reset)),
             "window_seconds": round(hc.now_t(st) - st.stats_reset, 6)}]


@projector("health.bgwriter")
def bgwriter(st, params):
    timed, req = hc.checkpoints(st, st.t)
    return [{"checkpoints_timed": timed, "checkpoints_req": req}]
