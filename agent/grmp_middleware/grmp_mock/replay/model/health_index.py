"""按索引的扫描计数(pg_stat_user_indexes 口径,自统计重置):把表计数器里的 idx_scan 分到具体索引上。

全库口径是 proj-sqlplan 的 model/sqlplan_usage.index_scans(按各 SQL 选中的计划分);它在的时候直接用它,
下面按条件列认索引的写法只是它出来之前的临时兜底。

每条 SQL 的 tables 一节写了对某表 idx_scan 时,走哪条索引:
  - 写了 `index: 索引名` 就用它(例 tables: {trade.t_order: {idx_scan: 1, tup_fetched: 18, index: idx_order_cust_time}});
  - 没写按语句正文的条件列认:索引前导列在 WHERE 里以 =、>=、<=、>、<、BETWEEN、IN 出现得越多越优先,
    一样多时主键优先;一列都对不上时用主键(再没有就用第一条索引)。
所以同一张表各索引的 idx_scan 之和 = 表的 idx_scan(与 st.table_counters 一致,含逐次执行)。
idx_tup_read 取 idx_tup_fetch 略多一点(索引项里有尚未清理的旧版本,待核实)。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from .catalog import Index, Table

try:                                     # 索引级扫描次数的全库口径(proj-sqlplan);还没出来时用本模块的临时兜底
    from . import sqlplan_usage as _plan
except ImportError:
    _plan = None

_OPS = r"(?:=|>=|<=|>|<|\bbetween\b|\bin\b)"


@dataclass(frozen=True)
class IndexUse:
    index: Index
    idx_scan: float
    idx_tup_read: float
    idx_tup_fetch: float


def _matched(text: str, cols: Sequence[str]) -> int:
    """索引前导列连续出现在条件里的个数。"""
    n = 0
    for col in cols:
        if re.search(r"\b%s\s*%s" % (re.escape(col), _OPS), text, re.I):
            n += 1
        else:
            break
    return n


def pick_index(sql, table: Table, t: float) -> Optional[Index]:
    """这条 SQL 对这张表做索引扫描时走的索引。"""
    live = table.live_indexes(t)
    if not live:
        return None
    eff = (sql.tables or {}).get(table.qualified) or {}
    named = str(eff.get("index", "")).lower()
    if named:
        hit = next((i for i in live if i.name.lower() == named), None)
        if hit is not None:
            return hit
    parts = re.split(r"\bwhere\b", sql.text, maxsplit=1, flags=re.I)
    where = parts[1] if len(parts) > 1 else ""
    scored = sorted(live, key=lambda i: (-_matched(where, i.cols), not i.primary, i.size.value(t)))
    best = scored[0]
    if _matched(where, best.cols) == 0:
        return next((i for i in live if i.primary), live[0])
    return best


def _calls_by_sql(st, t: float) -> Dict[int, Tuple[object, float]]:
    """自统计重置各 SQL 的执行次数:负载积分 + 逐次执行(st.executions,与 st.table_counters 同一口径)。"""
    wl = st.model.workload
    out: Dict[int, Tuple[object, float]] = {s.id: (s, wl.cum(s, "calls", st.stats_reset, t)) for s in st.sqls}
    for rec in st.executions(st.stats_reset, t):
        sql = wl.by_id(rec.sql_id) if rec.sql_id else None
        if sql is not None:
            prev = out.get(sql.id, (sql, 0.0))[1]
            out[sql.id] = (sql, prev + 1.0)
    return out


def _plan_usage(st, table: Table, tt: float) -> Dict[str, IndexUse]:
    """扫描次数取 sqlplan_usage.index_scans;取到的行数按扫描次数占表的比例分表的 idx_tup_fetch(各索引之和 = 表的)。"""
    tc = st.table_stat(table.qualified, tt).counters
    out = {}
    for i in table.live_indexes(tt):
        scans = float(_plan.index_scans(st, i.name, tt))
        fetch = tc["idx_tup_fetch"] * scans / tc["idx_scan"] if tc["idx_scan"] > 0 else 0.0
        out[i.name] = IndexUse(i, scans, fetch * 1.018 + scans * 0.06, fetch)
    return out


def index_usage(st, table: Table, t: Optional[float] = None) -> Dict[str, IndexUse]:
    """这张表各条(此刻存在的)索引的扫描计数。"""
    tt = st.t if t is None else t
    if _plan is not None and hasattr(_plan, "index_scans"):
        return _plan_usage(st, table, tt)
    acc: Dict[str, List[float]] = {i.name: [0.0, 0.0] for i in table.live_indexes(tt)}
    for sql, calls in _calls_by_sql(st, tt).values():
        eff = (sql.tables or {}).get(table.qualified)
        if not eff or not float(eff.get("idx_scan", 0) or 0) or calls <= 0:
            continue
        idx = pick_index(sql, table, tt)
        if idx is None:
            continue
        cur = acc[idx.name]
        acc[idx.name] = [cur[0] + calls * float(eff.get("idx_scan", 0)),
                         cur[1] + calls * float(eff.get("tup_fetched", eff.get("idx_tup_fetch", 0)) or 0)]
    out = {}
    for i in table.live_indexes(tt):
        scans, fetch = acc[i.name]
        out[i.name] = IndexUse(i, scans, fetch * 1.018 + scans * 0.06, fetch)
    return out
