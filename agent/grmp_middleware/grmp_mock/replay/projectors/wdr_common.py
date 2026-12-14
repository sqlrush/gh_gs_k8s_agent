"""history 家族(wdr / topsql / slowsql / diag 时段类)投影器共用的小工具。本模块不登记投影器。

- WDR 快照表(snapshot.*)、gs_asp 是 postgres 库里的普通表,备库上读到的是主库写入、经复制过来的同一份数据,
  所以这几类脚本在备库上按主库的世界算(wdr_state)。dbe_perf.* 实时视图仍是本实例自己的。
- to_char(…, 'YYYY-MM-DD HH24:MI:SS') 的列给去掉微秒的本地时间(格式化层按录像渲染成文本);
  只到分钟的写法(wdr.window)格式化层认不出,这里直接给文本 —— 那是 SQL 本身产出的字符串。
- 参数校验在 placeholder.render 里已做过类型检查;LIMIT 给负数时按真库报错。
"""
from __future__ import annotations

import datetime as _dt
import decimal as _dec
from typing import Optional, Tuple

from ..state import State
from . import _util as u


class SqlError(Exception):
    """按真库的报错原文回(backend 会把它当作执行失败)。"""


def wdr_state(st) -> State:
    """快照表与 gs_asp 的数据来自主库(备库是物理复制)。"""
    if not st.is_standby:
        return st
    primary = st.model.doc.primary().name
    return State(st.model, primary, st.t, st.db, st.local, st.script_sql)


def snap_pair(st, b_key: str, e_key: str, params) -> Tuple[Optional[object], Optional[object]]:
    """按参数取起止快照(不存在的给 None,与 WHERE snapshot_id = … 查不到行一致)。"""
    ws = wdr_state(st)
    return ws.snapshot(u.p_int(params, b_key, -1)), ws.snapshot(u.p_int(params, e_key, -1))


def sec(st, t: float) -> _dt.datetime:
    """to_char(…, 'YYYY-MM-DD HH24:MI:SS'):截到秒(to_char 不四舍五入)。"""
    return st.local(t).replace(microsecond=0)


def minute_text(st, t: float) -> str:
    return st.local(t).strftime("%Y-%m-%d %H:%M")


def limit_of(params, key: str = "limit", default: int = 50) -> int:
    n = u.p_int(params, key, default)
    if n < 0:
        raise SqlError("ERROR: LIMIT must not be negative")
    return n


def pg_round(x: float) -> int:
    """round(numeric) 是四舍五入、远离零。"""
    return int(x + 0.5) if x >= 0 else -int(-x + 0.5)


def int_div(a: int, b: int) -> Optional[int]:
    """bigint / bigint 的整除(向零截断);除数为 0(NULLIF)给 None。"""
    if not b:
        return None
    q = abs(a) // abs(b)
    return q if (a >= 0) == (b >= 0) else -q


def time_param(st, params, key: str) -> float:
    """CAST('…' AS TIMESTAMP) 的参数 → 场景时刻;认不出按真库报错。"""
    t = u.p_time(st, params, key)
    if t is None:
        raise SqlError('ERROR:  invalid input syntax for type timestamp: "%s"' % u.p_str(params, key))
    return t


def round_half_up(x: float, ndigits: int) -> float:
    """round(numeric, n):四舍五入、远离零(Python 的 round 是银行家舍入)。"""
    q = _dec.Decimal(1).scaleb(-ndigits)
    return float(_dec.Decimal(repr(float(x))).quantize(q, rounding=_dec.ROUND_HALF_UP))
