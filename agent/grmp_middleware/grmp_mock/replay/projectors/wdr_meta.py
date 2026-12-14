"""WDR 的快照与实例级窗口:wdr.snapshots、wdr.window、wdr.node_name、wdr.wdr_enabled、wdr.checkpoint、
wdr.redo_io、wdr.redo_io_live。

快照来自 State.snapshots()(整点 + offset 秒、编号连续、保留期内);窗口值 = 结束快照时刻的累计 − 起始快照时刻的累计。
快照号不存在时按 SQL 本身的形态回:窗口 / 列表查不到行就是 0 行;SUM 包了 COALESCE 的是一行 0。
"""
from __future__ import annotations

from ..model import history_inst as hi
from . import projector
from .wdr_common import limit_of, minute_text, pg_round, sec, snap_pair, wdr_state


@projector("wdr.snapshots")
def snapshots(st, params):
    ws = wdr_state(st)
    limit = limit_of(params, "limit", 20)
    rows = []
    for s in sorted(ws.snapshots(), key=lambda x: -x.id)[:limit]:
        rows.append({"snapshot_id": s.id, "start_ts": sec(st, s.t), "end_ts": sec(st, s.end_t),
                     "dur_min": pg_round((s.end_t - s.t) / 60.0)})
    return rows


@projector("wdr.window")
def window(st, params):
    b, e = snap_pair(st, "begin", "end", params)
    if b is None or e is None:
        return []
    return [{"b_start": minute_text(st, b.t), "e_start": minute_text(st, e.t), "dur": pg_round((e.t - b.t) / 60.0)}]


@projector("wdr.node_name")
def node_name(st, params):
    return [{"pgxc_node_name": st.inst.node_name}]


@projector("wdr.wdr_enabled")
def wdr_enabled(st, params):
    return [{"enable_wdr_snapshot": st.param("enable_wdr_snapshot", "on")}]


@projector("wdr.checkpoint")
def checkpoint(st, params):
    """内连接:两端快照都在才有差值;否则 SUM 为空,COALESCE 成 0。"""
    b, e = snap_pair(st, "b", "e", params)
    if b is None or e is None:
        return [{"checkpoints_timed": 0, "checkpoints_req": 0}]
    ws = wdr_state(st)
    tb, rb = hi.checkpoints(ws, b.t)
    te, re_ = hi.checkpoints(ws, e.t)
    return [{"checkpoints_timed": te - tb, "checkpoints_req": re_ - rb}]


@projector("wdr.redo_io")
def redo_io(st, params):
    b, e = snap_pair(st, "b", "e", params)
    if b is None or e is None:
        return [{"writes": 0, "blocks": 0}]
    ws = wdr_state(st)
    wb, kb = hi.redo(ws, b.t)
    we, ke = hi.redo(ws, e.t)
    return [{"writes": we - wb, "blocks": ke - kb}]


@projector("wdr.redo_io_live")
def redo_io_live(st, params):
    """实时视图 dbe_perf.file_redo_iostat:本实例自启动以来的累计(备库为 0,见 history_inst)。"""
    writes, blocks = hi.redo(st, st.t)
    return [{"writes": writes, "blocks": blocks}]

