"""列统计(pg_stats):与 proctune 家族用同一份 —— model/proc_colstats 按列名、类型、行数与收集时刻确定性生成,
世界在 tables[].column_stats 里逐列覆盖(写法见该模块说明)。sqltune.column_stats 与 proctune.column_stats 因此逐字相同。

本模块只做两件事:
  - 取「t 时刻之前最近一次收集」的那一份(收集时刻取世界 tables[].stats 的 last_analyze / last_autoanalyze 原始时刻,
    统计重置不影响 pg_stats);从未收集过的表在 pg_stats 里没有行,优化器按默认选择率估算;
  - 把数组文本(most_common_vals / most_common_freqs / histogram_bounds)解析成优化器用的数。
"""
from __future__ import annotations

import functools
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from . import proc_colstats as pc
from .catalog import Table
from .sqlplan_stats import analyzed_at


@dataclass(frozen=True)
class ColStat:
    attname: str
    n_distinct: float
    null_frac: float
    avg_width: int
    correlation: Optional[float]
    mcv: Tuple[str, ...] = ()
    mcf: Tuple[float, ...] = ()
    histogram: Tuple[str, ...] = ()

    def distinct(self, rows: float) -> float:
        return self.n_distinct if self.n_distinct > 0 else max(1.0, -self.n_distinct * rows)


def parse_array(text: str) -> Tuple[str, ...]:
    """anyarray::text → 元素列表(处理双引号与反斜杠转义)。"""
    body = (text or "").strip()
    if len(body) < 2 or body[0] != "{" or body[-1] != "}":
        return ()
    out, cur, quoted, i, s = [], [], False, 0, body[1:-1]
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s):
            cur.append(s[i + 1])
            i += 2
            continue
        if ch == '"':
            quoted = not quoted
        elif ch == "," and not quoted:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    if cur or s:
        out.append("".join(cur))
    return tuple(out)


def parse_freqs(text: str) -> Tuple[float, ...]:
    out = []
    for item in parse_array(text):
        try:
            out.append(float(item))
        except ValueError:
            continue
    return tuple(out)


def _compat(st, table: Table) -> str:
    db = st.model.catalog.database(table.db)
    return db.compat if db else "A"


@functools.lru_cache(maxsize=512)
def _cached(model, qualified: str, at: float, local_at, compat: str) -> Tuple[pc.ColStat, ...]:
    table = model.catalog.require_table(qualified)
    return tuple(pc.column_stats(table, table.row_count(at), at, local_at, compat))


def pg_stats(st, table: Table, t: float) -> List[pc.ColStat]:
    """t 时刻 pg_stats 里这张表的行(文本口径,原样给 sqltune.column_stats)。"""
    at = analyzed_at(st, table, t)
    if at is None:
        return []
    return list(_cached(st.model, table.qualified, float(at), st.local(at), _compat(st, table)))


def _planner_view(raw: pc.ColStat) -> ColStat:
    return ColStat(attname=raw.attname, n_distinct=float(raw.n_distinct), null_frac=float(raw.null_frac or 0.0),
                   avg_width=int(raw.avg_width), correlation=None if raw.correlation is None else float(raw.correlation),
                   mcv=parse_array(raw.most_common_vals), mcf=parse_freqs(raw.most_common_freqs),
                   histogram=parse_array(raw.histogram_bounds))


def table_stats(st, table: Table, t: float) -> Dict[str, ColStat]:
    return {raw.attname: _planner_view(raw) for raw in pg_stats(st, table, t)}


def column_stat(st, table: Table, col: str, t: float) -> Optional[ColStat]:
    """优化器眼里这一列的统计;表从未收集过返回 None。"""
    return table_stats(st, table, t).get(col)
