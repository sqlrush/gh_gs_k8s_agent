"""给计划树配上一次真实执行的数据(执行历史 query_plan 里的 actual time / rows / loops / Rows Removed by Filter)。

口径:根节点的结束时刻 = 这次执行耗时的 86%–93%(其余是解析、规划、网络,与录像里 db_time 与计划根节点的差一致);
  - 流式节点(扫描、Limit、连接)几乎立刻出第一行;阻塞节点(排序、聚合、Hash)要等子节点读完才出行;
  - 时间按各子树的估算代价分给子节点(嵌套循环内层按外层行数摊成每次循环的耗时);
  - 行数:根节点 = 这次返回的行数;Limit / Hash / 分区迭代 / 增删改的子节点与父节点同行数;其余取估算行数,
    世界 plans 里写了 actual.rows / actual.removed 的节点用写的值;过滤掉的行数按「过滤前估算 − 过滤后估算」推。
"""
from __future__ import annotations

from typing import Optional, Tuple

from .. import noise
from .sqlplan_nodes import PNode
from .sqlplan_render import Actual, ANode

_BLOCKING = ("Sort", "Aggregate", "Hash")
_PASS_ROWS = ("Limit", "Hash", "Partition Iterator", "ModifyTable")


def _start(node: PNode, end: float) -> float:
    if node.kind in _BLOCKING and not (node.kind == "Aggregate" and node.strategy == "Sorted"):
        return end * 0.996
    return min(end, 0.002 + end * 0.004)


def _removed(node: PNode, rows: float) -> float:
    given = node.actual_of("removed")
    if given is not None:
        return float(given)
    if node.prop("Filter") is None or node.fetched <= node.rows:
        return 0.0
    ratio = rows / node.rows if node.rows > 0 else 1.0
    return max(0.0, round((node.fetched - node.rows) * ratio))


def _sort_extra(node: PNode, rows: float) -> Tuple[Tuple[str, str], ...]:
    kb = max(25, int((rows * (node.width + 24)) / 1024.0) + 1)
    if node.actual_of("spill"):
        return (("Sort Method", "external merge  Disk: %dkB" % kb),)
    if node.actual_of("bounded"):
        return (("Sort Method", "top-N heapsort  Memory: %dkB" % min(kb, 64)),)
    return (("Sort Method", "quicksort  Memory: %dkB" % kb),)


def annotate(root: PNode, duration_ms: float, rows_out: float, *seed: object) -> ANode:
    end = duration_ms * (0.86 + 0.07 * noise.unit("plan-overhead", *seed))
    rows = float(rows_out)
    if root.kind == "Aggregate" and root.strategy in ("", "Plain", None):
        rows = max(rows, 1.0)                     # 不分组的聚合总出一行(count(*) 的 rows 记的是 0)
    return _walk(root, end, rows, 1.0)


def _walk(node: PNode, end: float, rows: float, loops: float) -> ANode:
    rows = float(node.actual_of("rows", rows))
    start = _start(node, end)
    extra = _sort_extra(node, rows) if node.kind == "Sort" else ()
    actual = Actual(start=start, end=end, rows=rows, loops=loops, removed=_removed(node, rows),
                    extra=extra)
    kids = _children(node, start, end, rows, loops)
    return ANode(node, actual, kids)


def _child_rows(parent: PNode, child: PNode, rows: float) -> float:
    if parent.kind in _PASS_ROWS:
        return rows
    if parent.kind == "Sort":
        return float(round(child.rows))
    return float(round(child.rows * (rows / parent.rows if parent.rows > 0 else 1.0))) if parent.kind in (
        "Bitmap Heap Scan", "Partitioned Bitmap Heap Scan") else float(round(child.rows))


def _children(node: PNode, start: float, end: float, rows: float, loops: float) -> Tuple[ANode, ...]:
    kids = node.children
    if not kids:
        return ()
    if node.kind == "Nested Loop" and len(kids) == 2:
        return _nest_loop(node, kids, end, rows)
    if node.kind == "Hash Join" and len(kids) == 2:
        outer, inner = kids
        share = inner.cost.total / max(node.cost.total, 1e-9)
        build = max(end * min(share, 0.6), 0.001)
        return (_walk(outer, end * 0.97, float(round(outer.rows)), loops), _walk(inner, build, float(round(inner.rows)), loops))
    child = kids[0]
    child_end = start * 0.985 if node.kind in _BLOCKING else end * 0.985
    if node.kind in ("Bitmap Heap Scan", "Partitioned Bitmap Heap Scan"):
        child_end = end * 0.3
    return tuple(_walk(c, child_end, _child_rows(node, c, rows), loops) for c in kids)


def _nest_loop(node: PNode, kids, end: float, rows: float) -> Tuple[ANode, ...]:
    outer, inner = kids
    outer_rows = float(outer.actual_of("rows", round(outer.rows)))
    inner_cost = inner.cost.total * max(outer_rows, 1.0)
    share = outer.cost.total / max(outer.cost.total + inner_cost, 1e-9)
    # 外层每取一行至少约 4 微秒(按代价占比算出来比这还快时以它为准,最多占一半)
    outer_end = min(max(end * 0.98 * share, 0.002, outer_rows * 0.004), end * 0.5)
    per_loop = max((end * 0.98 - outer_end) / max(outer_rows, 1.0), 0.001)
    inner_rows = float(round(rows / max(outer_rows, 1.0)))
    return (_walk(outer, outer_end, outer_rows, 1.0), _walk(inner, per_loop, inner_rows, max(outer_rows, 1.0)))


def inherit_hash_actual(node: PNode) -> PNode:
    """扩展 hash_actual_from_child(默认关闭):Hash 节点把子节点里世界写死的 actual rows 原样接过来
    (Hash 不过滤,实际行数与子节点相同);子节点没写 actual rows 的不动。返回新树,不改原树。"""
    from dataclasses import replace
    kids = tuple(inherit_hash_actual(c) for c in node.children)
    out = replace(node, children=kids) if kids != node.children else node
    if out.kind == "Hash" and kids and out.actual_of("rows") is None:
        rows = kids[0].actual_of("rows")
        if rows is not None:
            out = replace(out, actual=out.actual + (("rows", rows),))
    return out

