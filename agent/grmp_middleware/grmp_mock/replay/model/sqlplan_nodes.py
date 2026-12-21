"""计划树的节点与各类节点的构造(扫描、连接、排序、聚合、LIMIT、增删改)。代价一律走 sqlplan_cost 的公式。

PNode 是不可变的;构造函数都返回新节点。自动生成计划(sqlplan_auto)与世界手写计划(sqlplan_spec)共用这里的构造,
同一种节点在两条路上算出的代价、行数、写法完全一样。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Optional, Sequence, Tuple

from . import sqlplan_cost as C
from . import replay_ext
from . import sqlplan_partprune as PP
from .catalog import Index, Table
from .sqlplan_colstats import ColStat, table_stats
from .sqlplan_quals import Qual, clause_sel, deparse, joined, qual_ops
from .sqlplan_stats import PIndex, PTable, avg_width, planner_index, planner_table, tree_height

PART_KEY_HINTS = ("time", "date", "month", "_dt")


@dataclass(frozen=True)
class PNode:
    kind: str                                   # JSON 的 Node Type
    cost: C.Cost
    rows: float
    width: int
    relation: str = ""
    alias: str = ""
    index: str = ""
    backward: bool = False
    join_type: str = ""                         # Inner / Left / Semi / Anti
    strategy: str = ""                          # Plain / Sorted / Hashed
    operation: str = ""                         # Insert / Update / Delete
    props: Tuple[Tuple[str, Any], ...] = ()
    children: Tuple["PNode", ...] = ()
    fetched: float = 0.0                        # 过滤前取到的行数(估算;实际执行时「Rows Removed by Filter」按它推)
    actual: Tuple[Tuple[str, Any], ...] = ()    # 世界写死的实际值:rows / removed / share

    def prop(self, key: str, default: Any = None) -> Any:
        return next((v for k, v in self.props if k == key), default)

    def actual_of(self, key: str, default: Any = None) -> Any:
        return next((v for k, v in self.actual if k == key), default)


@dataclass(frozen=True)
class Ctx:
    """一次规划的上下文:世界状态、规划时刻、代价常数、写法开关。"""
    st: Any
    t: float
    cp: C.CostParams
    masked: bool = False            # 执行历史里的计划:常量打码
    multi: bool = False             # 多表:排序键、分组键带别名前缀
    custom: bool = False            # 绑定参数按执行时的具体取值估(执行历史、运行态)
    plan_mode: str = ""             # 扩展 generic_plan:generic / custom / 空串(原口径),见 sqlplan_mode


@dataclass(frozen=True)
class Rel:
    alias: str
    table: Table
    pt: PTable
    stats: Dict[str, Optional[ColStat]]
    types: Dict[str, str]
    quals: Tuple[Qual, ...]
    needed: Tuple[str, ...]
    parts: int = 0
    part_key: str = ""
    bounds: Tuple[str, ...] = ()                # 各分区上界(catalog 的 bound,有序;个数与 parts 相同才给)

    @property
    def rows(self) -> float:
        return C.clamp_rows(self.pt.rows * self.sel(self.quals))

    def sel(self, quals: Sequence[Qual]) -> float:
        return clause_sel(self.stats, self.types, self.pt.rows, quals)

    @property
    def width(self) -> int:
        return sum(self.col_width(c) for c in self.needed)

    def col_width(self, col: str) -> int:
        st = self.stats.get(col)
        return int(st.avg_width) if st is not None else avg_width(col, self.types.get(col, ""))

    @property
    def label_alias(self) -> str:
        return self.alias if self.alias != self.table.name else ""


def make_rel(ctx: Ctx, table: Table, alias: str, quals: Sequence[Qual], needed: Sequence[str], parts: int) -> Rel:
    types = dict(table.columns)
    known = table_stats(ctx.st, table, ctx.t)
    stats = {c: known.get(c) for c in types}
    key = str(table.extra.get("partition_key", "")) or next(
        (c for c, _t in table.columns if any(h in c for h in PART_KEY_HINTS)), "")
    keep = tuple(dict.fromkeys(c for c in needed if c in types))
    if ctx.custom:
        quals = [replace(q, custom=True) if q.is_param else q for q in quals]
    if replay_ext.on(ctx.st, "in_list_const_sel"):      # 扩展:IN (常量, …) 逐个常量取高频值(默认关闭)
        quals = [replace(q, in_consts=True) if q.op == "in" else q for q in quals]
    bounds = tuple(p.bound for p in table.partitions) if parts and len(table.partitions) == parts else ()
    return Rel(alias=alias, table=table, pt=planner_table(ctx.st, table, ctx.t), stats=stats, types=types,
               quals=tuple(quals), needed=keep, parts=parts, part_key=key if parts else "", bounds=bounds)


# ---------------------------------------------------------------- 写法

def cond_text(ctx: Ctx, rel: Rel, quals: Sequence[Qual], peer_types: Optional[Dict[str, Dict[str, str]]] = None,
              prefix_self: bool = False) -> str:
    peer_types = peer_types or {}
    parts = []
    for q in quals:
        typ = rel.types.get(q.column, "")
        rtyp = peer_types.get(q.rhs_alias, {}).get(q.rhs_column, "") if q.is_join else ""
        parts.append(deparse(q, typ, prefix=(rel.alias + ".") if prefix_self else "", masked=ctx.masked, rhs_typ=rtyp))
    return joined(parts)


def _props(*pairs: Tuple[str, Any]) -> Tuple[Tuple[str, Any], ...]:
    return tuple((k, v) for k, v in pairs if v not in ("", None, (), []))


# ---------------------------------------------------------------- 分区

def partitions_selected(ctx: Ctx, rel: Rel) -> Tuple[int, str]:
    """(选中的分区数, Selected Partitions 的写法)。分区键上有参数时是执行期裁剪,写 PART(待核实)。"""
    keyq = [q for q in rel.quals if q.column == rel.part_key and not q.is_join]
    if not keyq:
        return rel.parts, "1..%d" % rel.parts
    hit = _bound_selection(ctx, rel)
    if hit is not None:
        return hit.count, ("%d" % hit.first if hit.count == 1 else "%d..%d" % (hit.first, hit.first + hit.count - 1))
    frac = rel.sel(keyq)
    k = max(1, min(rel.parts, int(math.ceil(rel.parts * frac))))
    if any(q.is_param for q in keyq) and not ctx.masked:
        return k, "PART"
    lo = rel.parts - k + 1 if any(q.op in (">", ">=", "=") for q in keyq) else 1
    return k, ("%d" % lo if k == 1 else "%d..%d" % (lo, lo + k - 1))


def _bound_selection(ctx: Ctx, rel: Rel) -> Optional[PP.Selection]:
    """分区键条件全是常量、各分区都有上界时按边界数出选中的分区(sqlplan_partprune);否则 None,走估算。"""
    if not rel.bounds:
        return None
    keyq = [q for q in rel.quals if q.column == rel.part_key and not q.is_join]
    sizes = [p.heap.value(ctx.t) for p in rel.table.partitions]
    return PP.select(keyq, rel.types.get(rel.part_key, ""), rel.bounds, sizes)


def _wrap_partitions(ctx: Ctx, rel: Rel, node: PNode) -> PNode:
    if not rel.parts:
        return node
    k, label = partitions_selected(ctx, rel)
    inner = replace(node, kind="Partitioned " + node.kind, props=node.props + (("Selected Partitions", label),),
                    children=tuple(replace(c, kind="Partitioned " + c.kind) for c in node.children))
    iters = "PART" if label == "PART" else k
    return PNode("Partition Iterator", node.cost, node.rows, node.width, props=(("Iterations", iters),),
                 children=(inner,), fetched=node.fetched)


def _part_scale(ctx: Ctx, rel: Rel) -> float:
    if not rel.parts:
        return 1.0
    hit = _bound_selection(ctx, rel)
    if hit is not None:
        return hit.share
    k, _label = partitions_selected(ctx, rel)
    return k / float(rel.parts)


def _parts_scanned(ctx: Ctx, rel: Rel, scale: float) -> int:
    hit = _bound_selection(ctx, rel)
    if hit is not None:
        return hit.count
    return max(1, int(round(rel.parts * scale))) if rel.parts else 1


# ---------------------------------------------------------------- 扫描

def seq_scan(ctx: Ctx, rel: Rel, width: Optional[int] = None, rows: Optional[float] = None) -> PNode:
    scale = _part_scale(ctx, rel)
    pages, tuples = rel.pt.curpages * scale, rel.pt.rows * scale
    cost = C.seq_scan(ctx.cp, pages, tuples, ctx.cp.cpu_operator * qual_ops(rel.quals))
    est = rows if rows is not None else C.clamp_rows(rel.rows * (1.0 if rel.parts else 1.0))
    node = PNode("Seq Scan", cost, est, width or rel.width, relation=rel.table.name, alias=rel.label_alias,
                 props=_props(("Filter", cond_text(ctx, rel, rel.quals))), fetched=tuples)
    return _wrap_partitions(ctx, rel, node)


@dataclass(frozen=True)
class IndexChoice:
    index: Index
    index_quals: Tuple[Qual, ...]
    boundary: Tuple[Qual, ...]
    filters: Tuple[Qual, ...]
    eq_prefix: int


_BTREE_OPS = ("=", "in", "<", "<=", ">", ">=")


def match_index(rel: Rel, index: Index, join_quals: Sequence[Qual] = ()) -> Optional[IndexChoice]:
    """按索引列顺序认条件。边界条件:等值列一直往后走,遇到范围列收下后停;索引列上其余可用的条件
    (如 (txn_date, acct_no) 上的 acct_no = $1)也进 Index Cond,在索引项上逐个比对、不缩小扫描范围。
    前导列上没有条件时不走这条索引。"""
    pool = [q for q in list(rel.quals) + list(join_quals) if q.alias == rel.alias and q.op in _BTREE_OPS]
    boundary, eq_prefix = [], 0
    for col in index.cols:
        eqs = [q for q in pool if q.column == col and q.op in ("=", "in")]
        if eqs:
            boundary.extend(eqs[:1])
            eq_prefix += 1
            continue
        boundary.extend(q for q in pool if q.column == col and q.op not in ("=", "in") and not q.is_join)
        break
    if not boundary:
        return None
    taken = list(boundary)
    for col in index.cols:
        taken.extend(q for q in pool if q.column == col and q not in taken and (q.op in ("=", "in") or not q.is_join))
    order = {c: i for i, c in enumerate(index.cols)}
    taken.sort(key=lambda q: order.get(q.column, len(order)))
    filters = tuple(q for q in rel.quals if q not in taken)
    return IndexChoice(index, tuple(taken), tuple(boundary), filters, eq_prefix)


def _pindex(ctx: Ctx, rel: Rel, index: Index) -> PIndex:
    return planner_index(ctx.st, rel.pt, index, ctx.t)


def index_scan(ctx: Ctx, rel: Rel, ch: IndexChoice, backward: bool = False, loop_count: float = 1.0,
               peer_types=None, rows: Optional[float] = None, width: Optional[int] = None) -> PNode:
    pix = _pindex(ctx, rel, ch.index)
    scale = _part_scale(ctx, rel)
    parts = _parts_scanned(ctx, rel, scale)
    idx_pages, tuples = pix.pages * scale, rel.pt.rows * scale
    sel_b, sel_i = rel.sel(ch.boundary) * _join_sel(rel, ch.boundary), rel.sel(ch.index_quals) * _join_sel(rel, ch.index_quals)
    height = tree_height(pix.pages / parts, rel.pt.rows / parts)
    icost, _n = C.btree(ctx.cp, idx_pages, tuples, sel_b, len(ch.index_quals), height, loop_count)
    icost = C.Cost(icost.startup, icost.total + (parts - 1) * (height + 1) * 50.0 * ctx.cp.cpu_operator)
    corr = _leading_corr(rel, ch.index)
    cost = C.index_scan(ctx.cp, rel.pt.curpages * scale, tuples, icost, idx_pages, sel_i, corr,
                        ctx.cp.cpu_operator * qual_ops(ch.filters), loop_count)
    est = rows if rows is not None else C.clamp_rows(tuples * sel_i * rel.sel(ch.filters))
    node = PNode("Index Scan", cost, est, width or rel.width, relation=rel.table.name, alias=rel.label_alias,
                 index=ch.index.name, backward=backward,
                 props=_props(("Index Cond", cond_text(ctx, rel, ch.index_quals, peer_types)),
                              ("Filter", cond_text(ctx, rel, ch.filters))),
                 fetched=C.clamp_rows(tuples * sel_i))
    return _wrap_partitions(ctx, rel, node)


def bitmap_scan(ctx: Ctx, rel: Rel, ch: IndexChoice, rows: Optional[float] = None,
                width: Optional[int] = None) -> PNode:
    pix = _pindex(ctx, rel, ch.index)
    scale = _part_scale(ctx, rel)
    idx_pages, tuples = pix.pages * scale, rel.pt.rows * scale
    sel_b, sel_i = rel.sel(ch.boundary), rel.sel(ch.index_quals)
    icost, _n = C.btree(ctx.cp, idx_pages, tuples, sel_b, len(ch.index_quals), tree_height(pix.pages, rel.pt.rows))
    heap = C.bitmap_heap(ctx.cp, rel.pt.curpages * scale, tuples, icost.total, sel_i,
                         ctx.cp.cpu_operator * qual_ops(rel.quals))
    idx_rows = C.clamp_rows(tuples * sel_i)
    child = PNode("Bitmap Index Scan", icost, idx_rows, 0, index=ch.index.name,
                  props=_props(("Index Cond", cond_text(ctx, rel, ch.index_quals))))
    est = rows if rows is not None else C.clamp_rows(idx_rows * rel.sel(ch.filters))
    node = PNode("Bitmap Heap Scan", heap, est, width or rel.width, relation=rel.table.name, alias=rel.label_alias,
                 props=_props(("Recheck Cond", cond_text(ctx, rel, ch.index_quals)),
                              ("Filter", cond_text(ctx, rel, ch.filters))),
                 children=(child,), fetched=idx_rows)
    return _wrap_partitions(ctx, rel, node)


def _leading_corr(rel: Rel, index: Index) -> float:
    st = rel.stats.get(index.cols[0]) if index.cols else None
    return float(st.correlation or 0.0) if st is not None else 0.0


def _join_sel(rel: Rel, quals: Sequence[Qual]) -> float:
    """参数化扫描里的连接条件(col = 外表.列):每个外层行取 1/不同值个数。"""
    sel = 1.0
    for q in quals:
        if q.is_join:
            st = rel.stats.get(q.column)
            sel *= (1.0 / st.distinct(rel.pt.rows)) if st is not None else 0.005
    return sel
