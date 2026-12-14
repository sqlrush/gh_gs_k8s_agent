"""按代价自动生成计划(世界 plans 小节没写的 SQL,或技能送来的任意 SQL)。

规划口径(PostgreSQL 9.2 / openGauss 的路径选择,简化):
  - 每张表在顺序扫描、各条索引的索引扫描与位图扫描里按总代价取最便宜的;ORDER BY 能被索引顺序满足(等值前缀之后的列
    与排序列一致、方向一致)时多一条「按索引顺序、不用排序」的候选,带 LIMIT 时按取前 N 行的比例折算后比较。
  - 多表按 FROM 里的顺序左深连接:内表在连接列上有索引时试参数化嵌套循环(内层每个外层行探一次),再试哈希连接
    (小的一边建哈希表),取便宜的。连接行数 = 两边行数 × 1/max(两边连接列不同值个数)。
  - 之上依次是聚合(GROUP BY 用哈希聚合,没有 GROUP BY 的聚合是 Aggregate)、排序、LIMIT。
  - UPDATE / DELETE:扫描同上,上面一层 Update / Delete;INSERT … VALUES:Insert 之下一个 Result;
    INSERT … SELECT:查询部分照 SELECT 规划,上面一层 Insert。
认不出的表:系统表 / 视图(pg_、gs_、dbe_perf 等)给一个小表的通用扫描;业务里没有的表按真库报「relation 不存在」。
"""
from __future__ import annotations

import re
from dataclasses import replace
from typing import Dict, List, Optional, Sequence, Tuple

from . import sqlplan_cost as C
from . import sqlplan_upper as U
from .sqlplan_nodes import Ctx, IndexChoice, PNode, Rel, bitmap_scan, index_scan, make_rel, match_index, seq_scan
from .sqlplan_quals import Qual, from_preds
from .sqlplan_sqltext import Shape, shape
from .sqlplan_stats import avg_width, find_table

_INSERT_QUERY = re.compile(r"^\s*insert\s+into\s+[\w.\"]+(?:\s+(?:as\s+)?\w+)?(?:\s*\([^()]*\))?\s*(select|with)\b",
                           re.I | re.S)
SYSTEM_PREFIXES = ("pg_", "gs_", "dbe_perf.", "dbe_", "information_schema.", "snapshot.", "sys.", "pg_catalog.")


class PlanError(Exception):
    """真库会报的错(消息是 ERROR 之后的正文)。"""


def _is_system(name: str) -> bool:
    return any(name.startswith(p) or name.split(".")[-1].startswith(p) for p in SYSTEM_PREFIXES)


def _star(text: str) -> bool:
    return bool(re.search(r"\bselect\s+(distinct\s+)?(\w+\.)?\*", text, re.I))


# ---------------------------------------------------------------- 组装表

def build_rels(ctx: Ctx, sh: Shape, text: str, db: str, parts_of) -> Tuple[List[Rel], List[Qual]]:
    tables = []
    for ref in sh.tables:
        tb = find_table(ctx.st, ref.name, db)
        if tb is None:
            if _is_system(ref.name):
                continue
            # 真库报的是 SQL 里的写法(未加引号的标识符折成小写):写了 schema 就带 schema,没写就不带
            raise PlanError('relation "%s" does not exist on %s' % (ref.name, ctx.st.inst.node_name))
        tables.append((ref, tb))
    cols_of = {ref.alias: {c for c, _t in tb.columns} for ref, tb in tables}
    owner: Dict[str, str] = {}
    for alias, cols in cols_of.items():
        for c in cols:
            owner[c] = alias if c not in owner else ""
    single = tables[0][0].alias if len(tables) == 1 else None
    quals = from_preds(sh.preds, {c: a for c, a in owner.items() if a}, single)
    joins = [q for q in quals if q.is_join and q.rhs_alias in cols_of and q.alias in cols_of]
    star = _star(text)
    rels = []
    for ref, tb in tables:
        own = [q for q in quals if q.alias == ref.alias and not q.is_join]
        needed = list(cols_of[ref.alias]) if star else _needed(sh, ref.alias, cols_of[ref.alias], joins, single)
        ordered_needed = [c for c, _t in tb.columns if c in needed]
        rels.append(make_rel(ctx, tb, ref.alias, own, ordered_needed, parts_of(tb)))
    return rels, joins


def needed_map(st, sh: Shape, text: str, db: str) -> Dict[str, List[str]]:
    """每张表(按别名与表名两种键)上面几层要用到的列;SELECT * 是全部列。手写计划算宽度用。"""
    found = [(ref, find_table(st, ref.name, db)) for ref in sh.tables]
    found = [(ref, tb) for ref, tb in found if tb is not None]
    single = found[0][0].alias if len(found) == 1 else None
    out: Dict[str, List[str]] = {}
    for ref, tb in found:
        cols = {c for c, _t in tb.columns}
        want = cols if _star(text) else set(_needed(sh, ref.alias, cols, [], single))
        want |= {p.column for p in sh.preds if p.rhs_column and (p.alias == ref.alias or not p.alias) and p.column in cols}
        want |= {p.rhs_column for p in sh.preds if p.rhs_column and p.rhs_alias == ref.alias}
        ordered = [c for c, _t in tb.columns if c in want]
        out[ref.alias], out[tb.name] = ordered, ordered
    return out


def _needed(sh: Shape, alias: str, cols, joins: Sequence[Qual], single: Optional[str]) -> List[str]:
    want = set()
    for a, c in list(sh.select_cols) + [(a, c) for a, c, _d in sh.order_by] + list(sh.group_by):
        if c in cols and (a == alias or not a):
            want.add(c)
    for q in joins:
        if q.alias == alias:
            want.add(q.column)
        if q.rhs_alias == alias:
            want.add(q.rhs_column)
    return sorted(want)


# ---------------------------------------------------------------- 单表访问路径

def _order_dir(index_cols: Sequence[str], skip: int, keys: Sequence[Tuple[str, str, bool]]) -> Optional[bool]:
    """索引能满足 ORDER BY 时返回是否倒序扫描;不能返回 None。"""
    if not keys:
        return None
    cols = [c for _a, c, _d in keys]
    descs = {d for _a, _c, d in keys}
    if len(descs) != 1:
        return None
    for start in sorted({0, skip}):
        if list(index_cols[start:start + len(cols)]) == cols:
            return descs.pop()
    return None


def scan_candidates(ctx: Ctx, rel: Rel, keys: Sequence[Tuple[str, str, bool]]) -> List[Tuple[PNode, bool]]:
    out: List[Tuple[PNode, bool]] = [(seq_scan(ctx, rel), False)]
    for ix in rel.table.live_indexes(ctx.t):
        ch = match_index(rel, ix)
        back = _order_dir(ix.cols, ch.eq_prefix if ch else 0, keys)
        if ch is not None:
            out.append((index_scan(ctx, rel, ch, backward=bool(back)), back is not None))
            out.append((bitmap_scan(ctx, rel, ch), False))
        elif back is not None:
            full = IndexChoice(ix, (), (), rel.quals, 0)
            out.append((index_scan(ctx, rel, full, backward=back), True))
    return out


def _finish(ctx: Ctx, node: PNode, ordered: bool, keys, limit: Optional[int]) -> PNode:
    if keys and not ordered:
        node = U.sort_node(ctx, node, keys, float(limit) if limit else None)
    return U.limit_node(node, limit) if limit else node


def best_single(ctx: Ctx, rel: Rel, keys, limit: Optional[int]) -> PNode:
    finals = [_finish(ctx, n, o, keys, limit) for n, o in scan_candidates(ctx, rel, keys)]
    return min(finals, key=lambda n: (n.cost.total, n.cost.startup))


def best_scan(ctx: Ctx, rel: Rel) -> PNode:
    return min((n for n, _o in scan_candidates(ctx, rel, ())), key=lambda n: n.cost.total)


# ---------------------------------------------------------------- 连接

def _jsel(rels: Dict[str, Rel], quals: Sequence[Qual]) -> float:
    sel = 1.0
    for q in quals:
        nds = []
        for alias, col in ((q.alias, q.column), (q.rhs_alias, q.rhs_column)):
            rel = rels[alias]
            st = rel.stats.get(col)
            nd = st.distinct(rel.pt.rows) if st is not None else 200.0
            nds.append(min(nd, rel.rows))
        sel *= 1.0 / max(max(nds), 1.0)
    return sel


def _inner_side(q: Qual, alias: str) -> Qual:
    """把连接条件改写成「alias 这一侧的列 = 对端」。"""
    if q.alias == alias:
        return q
    return Qual(q.rhs_alias, q.rhs_column, q.op, "%s.%s" % (q.alias, q.column), q.alias, q.column)


def join_step(ctx: Ctx, rels: Dict[str, Rel], cur: PNode, done: List[str], rel: Rel, joins: Sequence[Qual],
              width: int, left: bool) -> PNode:
    jq = [_inner_side(q, rel.alias) for q in joins
          if (q.alias == rel.alias and q.rhs_alias in done) or (q.rhs_alias == rel.alias and q.alias in done)]
    rows = C.clamp_rows(cur.rows * rel.rows * _jsel(rels, jq)) if jq else C.clamp_rows(cur.rows * rel.rows)
    rows = max(rows, cur.rows) if left else rows
    jtype = "Left" if left else "Inner"
    types = {a: r.types for a, r in rels.items()}
    cands = []
    per_loop = C.clamp_rows(rows / max(cur.rows, 1.0))
    for ix in rel.table.live_indexes(ctx.t):
        ch = match_index(rel, ix, jq)
        if ch is not None and any(q.is_join for q in ch.index_quals):
            inner = index_scan(ctx, rel, ch, loop_count=max(cur.rows, 1.0), peer_types=types, rows=per_loop)
            cands.append(U.nest_loop(ctx, cur, inner, rows, width, jtype))
    scan = best_scan(ctx, rel)
    if jq:
        outer, inner = (cur, scan) if scan.rows <= cur.rows or left else (scan, cur)
        outer_aliases = done if outer is cur else [rel.alias]
        cond = U.join_cond(ctx, jq, types, outer_aliases)
        nd = _inner_distinct(rels, jq, rel.alias if inner is scan else None)
        cands.append(U.hash_join(ctx, outer, inner, rows, width, cond, len(jq), nd, jtype))
    else:
        cands.append(U.nest_loop(ctx, cur, scan, rows, width, jtype))
    return min(cands, key=lambda n: n.cost.total)


def _inner_distinct(rels: Dict[str, Rel], jq: Sequence[Qual], inner_alias: Optional[str]) -> float:
    """哈希表一侧连接列的不同值个数(jq 已改写成「新表一侧在左」)。inner_alias 为 None 表示建哈希表的是已连接的那一侧。"""
    q = jq[0]
    alias, col = (q.alias, q.column) if inner_alias is not None else (q.rhs_alias, q.rhs_column)
    rel = rels[alias]
    st = rel.stats.get(col)
    return min(st.distinct(rel.pt.rows), rel.rows) if st is not None else 200.0


# ---------------------------------------------------------------- 整条语句

def plan_select(ctx: Ctx, sh: Shape, rels: List[Rel], joins: Sequence[Qual]) -> PNode:
    by_alias = {r.alias: r for r in rels}
    keys = list(sh.order_by)
    grouped = bool(sh.group_by) or sh.aggregates > 0
    if len(rels) == 1 and not grouped:
        return best_single(ctx, rels[0], keys, sh.limit)
    if len(rels) == 1:
        node = best_scan(ctx, rels[0])
    else:
        node, done, width = best_scan(ctx, rels[0]), [rels[0].alias], rels[0].width
        for rel in rels[1:]:
            width += rel.width
            node = join_step(ctx, by_alias, node, done, rel, joins, width, rel.alias in sh.left_joins)
            done.append(rel.alias)
    if grouped:
        groups = U.estimate_groups(by_alias, sh.group_by, node.rows)
        node = U.agg_node(ctx, node, sh.group_by, max(sh.aggregates, 0), groups,
                          U.agg_width(by_alias, sh.group_by, sh.aggregates))
    return _finish(ctx, node, False, keys, sh.limit)


def _insert_select(ctx: Ctx, sh: Shape, rels: List[Rel], text: str, db: str, parts_of) -> Optional[PNode]:
    m = _INSERT_QUERY.match(text)
    if m is None:
        return None
    target = next((r for r in rels if sh.tables and r.alias == sh.tables[0].alias), rels[0])
    child = auto_plan(ctx, text[m.start(1):], db, parts_of)
    return U.modify_node("Insert", target.table.name, target.label_alias, child)


def plan_modify(ctx: Ctx, sh: Shape, rels: List[Rel]) -> PNode:
    rel = rels[0]
    if sh.kind == "insert":
        width = sum(avg_width(c, t) for c, t in rel.table.columns)
        return U.modify_node("Insert", rel.table.name, rel.label_alias, U.result_node(width))
    row_width = sum(avg_width(c, t) for c, t in rel.table.columns) + 6
    scan = min((n for n, _o in scan_candidates(ctx, rel, ())), key=lambda n: n.cost.total)
    scan = _rewidth(scan, row_width if sh.kind == "update" else 6)
    return U.modify_node(sh.kind.capitalize(), rel.table.name, rel.label_alias, scan)


def _rewidth(node: PNode, width: int) -> PNode:
    return replace(node, width=width, children=tuple(_rewidth(c, width) if c.kind != "Bitmap Index Scan" else c
                                                     for c in node.children))


def system_scan(name: str) -> PNode:
    return PNode("Seq Scan", C.Cost(0.0, 10.0), 1000.0, 64, relation=name.split(".")[-1])


def auto_plan(ctx: Ctx, text: str, db: str, parts_of) -> PNode:
    sh = shape(text)
    if sh.kind == "other":
        word = (text.strip().split() or [""])[0]
        raise PlanError('syntax error at or near "%s"' % word)
    if not sh.tables:
        return U.result_node(0)
    rels, joins = build_rels(ctx, sh, text, db, parts_of)
    if not rels:
        return system_scan(sh.tables[0].name)
    pages = float(sum(r.pt.curpages for r in rels))
    ctx2 = replace(ctx, cp=replace(ctx.cp, total_pages=max(pages, 1.0)), multi=len(rels) > 1)
    if sh.kind == "insert":
        node = _insert_select(ctx, sh, rels, text, db, parts_of)
        if node is not None:
            return node
    if sh.kind in ("insert", "update", "delete"):
        return plan_modify(ctx2, sh, rels)
    return plan_select(ctx2, sh, rels, joins)
