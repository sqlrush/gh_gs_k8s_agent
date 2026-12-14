"""表级 idx_scan / idx_tup_fetch 扣掉已删索引名下的次数(pg_stat_all_tables 口径)。

真库的 pg_stat_all_tables.idx_scan 是视图现算的 sum(pg_stat_get_numscans(各索引)),只加此刻还在的索引;
idx_tup_fetch 同理(各索引取到的行 + 表自身)。删掉一条索引,表级 idx_scan 随之变小 —— 回放若照旧累计,
等于在库里留了删索引的痕迹(还会把「删了哪条常用索引」直接漏出来)。
做法:该表在 t 之前删掉的索引,按 sqlplan_usage.table_scans(删除时刻起冻结)扣掉它名下的扫描次数,
idx_tup_fetch 按同比例扣。跨删除时刻的快照差值里会出现负数,真库也是这样。

table_scans 选索引时会调规划器,规划器又读 st.table_stat → 表计数器:计算期间置忙标记,重入时直接返回原值
(规划只用行数、块数类计数,用不到 idx_scan),并且这期间算出的 table_stat 不进缓存(见 State.table_stat)。
"""
from __future__ import annotations

from typing import Dict, Mapping

BUSY_KEY = "_dropped_scans_busy"


def busy(st) -> bool:
    return bool(st.__dict__.get(BUSY_KEY))


def minus_dropped(st, qualified: str, t: float, counters: Mapping[str, float]) -> Dict[str, float]:
    out = dict(counters)
    table = st.model.catalog.table(qualified)
    gone = [i for i in (table.indexes if table is not None else ()) if i.dropped is not None and i.dropped <= t]
    total = float(out.get("idx_scan", 0.0))
    if not gone or total <= 0 or busy(st):
        return out
    from . import sqlplan_usage                        # 惰性:sqlplan 家族依赖规划器,不在 state 加载时拉进来
    st.__dict__[BUSY_KEY] = True
    try:
        scans = sqlplan_usage.table_scans(st, table.qualified, t)
    finally:
        st.__dict__[BUSY_KEY] = False
    lost = min(total, sum(scans.get(i.name.lower(), 0.0) for i in gone))
    if lost <= 0:
        return out
    out["idx_scan"] = total - lost
    if "idx_tup_fetch" in out:
        out["idx_tup_fetch"] = float(out["idx_tup_fetch"]) * (total - lost) / total
    return out
