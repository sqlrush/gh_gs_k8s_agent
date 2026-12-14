"""范围分区按分区边界裁剪:分区键上的条件全是常量、且每个分区都写了上界(catalog 的 bound)时,
数出与条件区间相交的分区;认不出来就返回 None,由 sqlplan_nodes 退回「选择率 × 分区数」的估算。

口径:
  - 分区 i 覆盖 [bound_{i-1}, bound_i),第一个分区的下界是负无穷;bound 写 MAXVALUE 表示正无穷。
  - 条件:>= / > / <= / < / =(BETWEEN 在取条件时已拆成 >= 与 <=);同一侧有多条取最紧的,同值时开区间更紧。
  - 比较认类型:date / timestamp 解析成时间再比('2026-06-01' 与 '2026-06-01 00:00:00' 等价);数值类按数值比。
  - 下列情况一律返回 None(退回旧估算):条件里有绑定参数或连接条件、有不认识的运算符、取值或边界解析不了、
    列类型既不是时间也不是数值、边界不是严格递增、条件区间为空、一个分区都不相交。
  - 选中分区的扫描量:这些分区本体之和占全表的比例(分区都没有大小时按个数比例)。
"""
from __future__ import annotations

import datetime as _dt
import functools
import math
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from .sqlplan_quals import Qual, literal_text, parse_ts
from .sqlplan_stats import base_type

_TIME_TYPES = frozenset({"date", "timestamp", "timestamptz", "smalldatetime"})
_NUM_TYPES = frozenset({"smallint", "int2", "integer", "int", "int4", "bigint", "int8", "numeric", "decimal",
                        "number", "real", "float4", "float8", "double precision", "float"})
_EPOCH = _dt.datetime(1970, 1, 1)
_MAXVALUE = "MAXVALUE"


@dataclass(frozen=True)
class Selection:
    first: int          # 第一个选中分区的序号(从 1 起)
    count: int          # 选中几个(相交的分区总是连续的一段)
    share: float        # 选中分区占全表扫描量的比例


@dataclass(frozen=True)
class _Edge:
    value: float
    inclusive: bool


def _value(text: str, base: str) -> Optional[float]:
    raw = literal_text(str(text).strip())
    if base in _TIME_TYPES:
        ts = parse_ts(raw)
        return (ts - _EPOCH).total_seconds() if ts is not None else None
    if base in _NUM_TYPES:
        try:
            num = float(raw)
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    return None


@functools.lru_cache(maxsize=256)
def _edges(bounds: Tuple[str, ...], base: str) -> Optional[Tuple[float, ...]]:
    """各分区上界的数值;有一个解析不了或不是严格递增就是 None。"""
    out = []
    for b in bounds:
        raw = literal_text(str(b).strip())
        val = math.inf if raw.upper() == _MAXVALUE else _value(raw, base)
        if val is None:
            return None
        out.append(val)
    if any(nxt <= cur for cur, nxt in zip(out, out[1:])):
        return None
    return tuple(out)


def _tighter_lower(cur: _Edge, new: _Edge) -> _Edge:
    if new.value > cur.value or (new.value == cur.value and not new.inclusive):
        return new
    return cur


def _tighter_upper(cur: _Edge, new: _Edge) -> _Edge:
    if new.value < cur.value or (new.value == cur.value and not new.inclusive):
        return new
    return cur


def _range(quals: Sequence[Qual], base: str) -> Optional[Tuple[_Edge, _Edge]]:
    """条件合成的区间 (下界, 上界);认不出或为空返回 None。"""
    lo, hi = _Edge(-math.inf, True), _Edge(math.inf, True)
    for q in quals:
        val = _value(q.rhs, base)
        if val is None:
            return None
        if q.op == "=":
            lo, hi = _tighter_lower(lo, _Edge(val, True)), _tighter_upper(hi, _Edge(val, True))
        elif q.op in (">", ">="):
            lo = _tighter_lower(lo, _Edge(val, q.op == ">="))
        elif q.op in ("<", "<="):
            hi = _tighter_upper(hi, _Edge(val, q.op == "<="))
        else:
            return None
    if lo.value > hi.value or (lo.value == hi.value and not (lo.inclusive and hi.inclusive)):
        return None
    return lo, hi


def _hits(edges: Sequence[float], lo: _Edge, hi: _Edge) -> List[int]:
    """与区间相交的分区下标(从 0 起)。分区 i 是 [edges[i-1], edges[i]),取值连续,所以
    「有取值 < 上界 edges[i] 且满足下界」⇔ lo < edges[i];「分区下沿满足上界」⇔ edges[i-1] ≤ hi(闭)/ < hi(开)。"""
    out = []
    prev = -math.inf
    for i, edge in enumerate(edges):
        upper_ok = prev <= hi.value if hi.inclusive else prev < hi.value
        if lo.value < edge and upper_ok:
            out.append(i)
        prev = edge
    return out


def select(quals: Sequence[Qual], col_type: str, bounds: Sequence[str],
           sizes: Sequence[float]) -> Optional[Selection]:
    """分区键上的条件 quals、分区键类型、各分区上界与本体大小 → 选中的分区;认不出返回 None。"""
    if not quals or not bounds or any(not q.is_const for q in quals):
        return None
    base = base_type(col_type)
    edges = _edges(tuple(str(b) for b in bounds), base)
    if edges is None:
        return None
    rng = _range(quals, base)
    if rng is None:
        return None
    hits = _hits(edges, *rng)
    if not hits:
        return None
    total = float(sum(sizes)) if len(sizes) == len(bounds) else 0.0
    share = sum(sizes[i] for i in hits) / total if total > 0 else len(hits) / float(len(bounds))
    return Selection(first=hits[0] + 1, count=len(hits), share=share)
