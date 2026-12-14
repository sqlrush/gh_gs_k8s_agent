"""窗口内等待与时间模型(waitevent 家族):waitevent.events、waitevent.instance_time。

两条都是「结束快照减起始快照」:快照表里存的是快照那一刻的累计值(等待事件自实例启动的次数与总时长、
时间模型十项),取 State.wait_totals / State.time_model 在快照时刻的值,向下取整(快照表是整数列,与 WDR 家族
model/history_inst.py 同一取整);所以窗口增量 = 两个累计值之差,同一窗口在 wdr.* 里按类相加也对得上。
- 快照表在主库写、经日志复制到备库,备库上读到的是主库的快照(待核实),这里统一用主库实例的 State。
- events:等待事件视图把内核认识的事件全部列出(没发生过的次数为 0),所以起始快照里没有的事件按 0 算;
  STATUS / NONE 类整类不要(07-REP 的 REP-4:wait wal sync、flush data 这类是 STATUS,看不到)。
- 任一快照号不存在,JOIN 不出行,返回空。
"""
from __future__ import annotations

import math
from typing import Dict, Tuple

from ..model.realtime_stats import primary_state, wait_class
from . import _util as u
from . import projector

_SKIP_CLASSES = frozenset({"STATUS", "NONE"})


def _snap_pair(st, params):
    pst = primary_state(st)
    b, e = pst.snapshot(u.p_int(params, "b", -1)), pst.snapshot(u.p_int(params, "e", -1))
    return pst, b, e


def _wait_cum(st, t: float) -> Dict[Tuple[str, str], Tuple[int, int]]:
    out: Dict[Tuple[str, str], Tuple[int, int]] = {}
    for event, w in st.wait_totals(t).items():
        out[(wait_class(event), event)] = (int(math.floor(w.count)), int(math.floor(w.time_us)))
    return out


@projector("waitevent.events")
def events(st, params):
    pst, b, e = _snap_pair(st, params)
    if b is None or e is None:
        return []
    before, after = _wait_cum(pst, b.t), _wait_cum(pst, e.t)
    rows = []
    for (cls, event), (waits, wt) in after.items():
        if cls.upper() in _SKIP_CLASSES:
            continue
        w0, t0 = before.get((cls, event), (0, 0))
        if wt - t0 > 0:
            rows.append({"wait_class": cls, "event": event, "waits": waits - w0, "wait_us": wt - t0})
    rows.sort(key=lambda r: (-r["wait_us"], r["wait_class"], r["event"]))
    return rows[:max(0, u.p_int(params, "top", 10))]


def _time_cum(st, t: float) -> Dict[str, int]:
    return {k: int(math.floor(v)) for k, v in st.time_model(t).items()}


@projector("waitevent.instance_time")
def instance_time(st, params):
    pst, b, e = _snap_pair(st, params)
    if b is None or e is None:
        return []
    before, after = _time_cum(pst, b.t), _time_cum(pst, e.t)
    rows = [{"stat_name": k, "delta_us": v - before.get(k, 0)} for k, v in after.items() if k in before]
    rows.sort(key=lambda r: (-r["delta_us"], r["stat_name"]))
    return rows
