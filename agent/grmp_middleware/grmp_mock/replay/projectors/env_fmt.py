"""env / config / change / session 家族共用的小工具(本模块不登记投影器)。"""
from __future__ import annotations

import datetime as _dt
from typing import Optional

from ..state import State


def to_char(st, t: Optional[float]) -> str:
    """to_char(ts, 'YYYY-MM-DD HH24:MI:SS') 的结果:秒以下截掉(不是四舍五入);空值按 COALESCE(…, '') 给空串。"""
    if t is None:
        return ""
    return st.local(t).strftime("%Y-%m-%d %H:%M:%S")


def local_sec(st, t: Optional[float]) -> Optional[_dt.datetime]:
    """截到整秒的本地时间(脚本里 to_char 到秒、再由格式化层按文本时间列渲染时用)。"""
    return None if t is None else st.local(t).replace(microsecond=0)


def epoch_secs(seconds: float) -> int:
    """EXTRACT(EPOCH FROM interval)::bigint:双精度转 bigint 按就近取整。"""
    return int(round(seconds))


def primary_state(st) -> State:
    """同一时刻主库上的 State。WDR 快照表(snapshot.*)是 postgres 库里的普通表,随复制同步:
    备库上查到的是主库拍的快照(待核实)。"""
    if not st.is_standby:
        return st
    return State(st.model, st.model.doc.primary().name, st.t, st.db, st.local, st.script_sql)
