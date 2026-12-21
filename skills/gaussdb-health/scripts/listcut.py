"""明细截断的数据侧(v1.7.1 rc6):哪张明细只列了前 N 条、同一份体检里的汇总数是多少。说法统一在 common/wl/cuthint.py。

长事务与空闲事务维度按 limit=top 取事务最老的 top 个会话;连接维度按状态数出「事务中空闲」的总数(health.conn_states)。
明细取满了 top 行、其中事务中空闲的条数却少于连接维度的总数时,事务中空闲的明细不全 —— 结论要按应用、语句看分布时,
只看这几条会以偏概全。两条 SQL 不是同一时刻取的:明细没取满时不判截断(差额只能是取数间隔里状态变了)。
纯函数,返回新的维度列表,不改入参。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import dataclasses
from typing import Optional, Sequence

from model import DIM_CONN, DIM_XACT

IIT = "idle in transaction"
XACT_WHAT = "事务中空闲会话"
STATE_COL = 2           # 长事务明细的列:pid / user / state / 时长(s) / query


def _dim(dims: Sequence, name: str):
    return next((d for d in dims if d.dimension == name and d.available), None)


def xact_cut(dims: Sequence, top: int) -> Optional[dict]:
    conn, xact = _dim(dims, DIM_CONN), _dim(dims, DIM_XACT)
    if conn is None or xact is None or top <= 0 or len(xact.rows) < top:
        return None
    total = (conn.raw or {}).get("iit")
    shown = sum(1 for row in xact.rows if len(row) > STATE_COL and row[STATE_COL] == IIT)
    if isinstance(total, bool) or not isinstance(total, int) or total <= shown:
        return None
    return {"shown": shown, "total": total, "what": XACT_WHAT}


def with_cuts(dims: Sequence, top: int) -> list:
    cut = xact_cut(dims, top)
    if not cut:
        return list(dims)
    return [dataclasses.replace(d, cut=cut) if d.dimension == DIM_XACT else d for d in dims]
