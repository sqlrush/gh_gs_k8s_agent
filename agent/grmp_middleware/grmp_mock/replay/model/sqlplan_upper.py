"""扫描之上的节点:嵌套循环、哈希连接、排序、聚合、LIMIT、增删改、Result。代价走 sqlplan_cost。"""
from __future__ import annotations

import math
from typing import Dict, Optional, Sequence, Tuple

from . import sqlplan_cost as C
from .sqlplan_nodes import Ctx, PNode, Rel
from .sqlplan_quals import Qual, deparse, joined


def nest_loop(ctx: Ctx, outer: PNode, inner: PNode, rows: float, width: int, join_type: str = "Inner",
              join_filter: str = "") -> PNode:
    inner_rows = max(inner.rows, 1.0)
    cost = C.nestloop(ctx.cp, outer.cost, outer.rows, inner.cost, inner_rows,
                      ctx.cp.cpu_operator if join_filter else 0.0)
    props = (("Join Filter", join_filter),) if join_filter else ()
    return PNode("Nested Loop", cost, rows, width, join_type=join_type, props=props, children=(outer, inner))


def hash_node(inner: PNode) -> PNode:
    return PNode("Hash", C.Cost(inner.cost.total, inner.cost.total), inner.rows, inner.width, children=(inner,))


def hash_join(ctx: Ctx, outer: PNode, inner: PNode, rows: float, width: int, cond: str, n_clauses: int,
              inner_distinct: float, join_type: str = "Inner") -> PNode:
    buckets, batches = C.hash_batches(ctx.cp, inner.rows, inner.width)
    bucket_frac = max(1.0 / max(inner_distinct, 1.0), 1.0 / (buckets * batches))
    cost = C.hashjoin(ctx.cp, outer.cost, outer.rows, outer.width, inner.cost, inner.rows, inner.width,
                      n_clauses, bucket_frac, rows)
    return PNode("Hash Join", cost, rows, width, join_type=join_type, props=(("Hash Cond", cond),),
                 children=(outer, hash_node(inner)))


def join_cond(ctx: Ctx, quals: Sequence[Qual], types: Dict[str, Dict[str, str]], outer_aliases: Sequence[str]) -> str:
    """Hash Cond / Join Filter 的写法:外表一侧在左,都带别名前缀。"""
    parts = []
    for q in quals:
        left_alias, left_col, right_alias, right_col = q.alias, q.column, q.rhs_alias, q.rhs_column
        if left_alias not in outer_aliases and right_alias in outer_aliases:
            left_alias, left_col, right_alias, right_col = right_alias, right_col, left_alias, left_col
        typ = types.get(left_alias, {}).get(left_col, "")
        rtyp = types.get(right_alias, {}).get(right_col, "")
        flipped = Qual(left_alias, left_col, q.op, "%s.%s" % (right_alias, right_col), right_alias, right_col)
        parts.append(deparse(flipped, typ, prefix=left_alias + ".", masked=ctx.masked, rhs_typ=rtyp))
    return joined(parts)


def sort_keys(ctx: Ctx, keys: Sequence[Tuple[str, str, bool]]) -> Tuple[str, ...]:
    out = []
    for alias, col, desc in keys:
        ref = "%s.%s" % (alias, col) if ctx.multi and alias else col
        out.append(ref + (" DESC" if desc else ""))
    return tuple(out)


def sort_node(ctx: Ctx, child: PNode, keys: Sequence[Tuple[str, str, bool]], limit: Optional[float] = None) -> PNode:
    cost = C.sort(ctx.cp, child.cost, child.rows, child.width, limit)
    spill = (("spill", True),) if C.sort_spills(ctx.cp, child.rows, child.width, limit) else ()
    bounded = (("bounded", float(limit)),) if limit is not None and 0 < limit < child.rows else ()
    return PNode("Sort", cost, child.rows, child.width, props=(("Sort Key", sort_keys(ctx, keys)),),
                 children=(child,), actual=spill + bounded)


def limit_node(child: PNode, count: float) -> PNode:
    rows = C.clamp_rows(min(float(count), child.rows))
    return PNode("Limit", C.limit(child.cost, child.rows, float(count)), rows, child.width, children=(child,))


def group_keys(ctx: Ctx, keys: Sequence[Tuple[str, str]]) -> Tuple[str, ...]:
    return tuple(("%s.%s" % (a, c)) if ctx.multi and a else c for a, c in keys)


def agg_node(ctx: Ctx, child: PNode, keys: Sequence[Tuple[str, str]], n_aggs: int, groups: float, width: int,
             strategy: str = "") -> PNode:
    if not keys:
        return PNode("Aggregate", C.agg_plain(ctx.cp, child.cost, child.rows, n_aggs), 1.0, width,
                     strategy="Plain", children=(child,))
    groups = C.clamp_rows(min(groups, child.rows))
    strategy = strategy or "Hashed"
    if strategy == "Sorted":
        cost = C.agg_sorted(ctx.cp, child.cost, child.rows, len(keys), n_aggs, groups)
    else:
        cost = C.agg_hashed(ctx.cp, child.cost, child.rows, len(keys), n_aggs, groups)
    return PNode("Aggregate", cost, groups, width, strategy=strategy,
                 props=(("Group By Key", group_keys(ctx, keys)),), children=(child,))


def estimate_groups(rels: Dict[str, Rel], keys: Sequence[Tuple[str, str]], input_rows: float) -> float:
    """estimate_num_groups:同一张表的分组列不同值个数相乘(不超过表行数);表被条件过滤过时按
    n·(1 − (1 − 过滤后行数/表行数)^(表行数/n)) 折算(PostgreSQL 9.6 起的写法,openGauss 是否同此待核实);
    各表相乘后向上取整,再不超过输入行数。"""
    per_rel: Dict[int, List] = {}
    loose = 1.0
    for alias, col in keys:
        rel = rels.get(alias) or next((r for r in rels.values() if col in r.types), None)
        stat = rel.stats.get(col) if rel else None
        nd = max(1.0, stat.distinct(rel.pt.rows)) if stat is not None else 200.0
        if rel is None:
            loose *= nd
            continue
        per_rel.setdefault(id(rel), [rel, 1.0])[1] *= nd
    total = loose
    for rel, nd in per_rel.values():
        tuples = max(rel.pt.rows, 1.0)
        nd = min(nd, tuples)
        if 0 < rel.rows < tuples:
            nd *= 1.0 - (1.0 - rel.rows / tuples) ** (tuples / nd)
        total *= max(1.0, nd)
    return C.clamp_rows(min(math.ceil(total), input_rows))


def modify_node(op: str, rel_name: str, alias: str, child: PNode) -> PNode:
    return PNode("ModifyTable", child.cost, child.rows, child.width, relation=rel_name, alias=alias, operation=op,
                 children=(child,))


def result_node(width: int) -> PNode:
    return PNode("Result", C.Cost(0.0, 0.01), 1.0, width)


def agg_width(rels: Dict[str, Rel], keys: Sequence[Tuple[str, str]], n_aggs: int) -> int:
    from .sqlplan_stats import avg_width
    w = 0
    for alias, col in keys:
        rel = rels.get(alias) or next((r for r in rels.values() if col in r.types), None)
        w += avg_width(col, rel.types.get(col, "")) if rel else 8
    return w + 8 * n_aggs + (24 if n_aggs > 1 else 0)
