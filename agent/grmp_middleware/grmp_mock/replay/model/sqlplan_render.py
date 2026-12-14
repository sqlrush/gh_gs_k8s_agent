"""计划树的三种写法(EXPLAIN 的 TEXT / JSON / YAML)与带实际执行数据的 TEXT(执行历史 query_plan)。

TEXT:PostgreSQL 树形,一行一个元素(EXPLAIN 每行一条结果)。根节点不缩进;第 d 层节点缩进 6(d−1)+2 再写 "->  ";
属性行缩进 6d+2。openGauss 的分组键写 "Group By Key:",分区扫描写 "Selected Partitions:  1..3"(冒号后两个空格)。
JSON:EXPLAIN (FORMAT JSON) 的结构(Python 列表 / 字典,中间件按 json 列回文本);连接节点带 "Inner Unique": false
(与录像一致)。YAML:PostgreSQL 的 YAML 写法,代价两位小数、字符串带双引号、"Plans: " 后有空格。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .sqlplan_nodes import PNode

_SCANS_ON = ("Seq Scan", "Bitmap Heap Scan", "Partitioned Seq Scan", "Partitioned Bitmap Heap Scan")
_INDEX_SCANS = ("Index Scan", "Index Only Scan", "Partitioned Index Scan", "Partitioned Index Only Scan")
_BITMAP_INDEX = ("Bitmap Index Scan", "Partitioned Bitmap Index Scan")
_AGG_NAMES = {"Plain": "Aggregate", "Sorted": "GroupAggregate", "Hashed": "HashAggregate"}
_LIST_PROPS = ("Sort Key", "Group By Key")


@dataclass(frozen=True)
class Actual:
    """一个节点的实际执行数据(毫秒、行数、循环次数、被过滤掉的行数,另带排序方式一类的附加行)。"""
    start: float
    end: float
    rows: float
    loops: float
    removed: float = 0.0
    extra: Tuple[Tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ANode:
    node: PNode
    actual: Optional[Actual]
    children: Tuple["ANode", ...]


def plain(node: PNode) -> ANode:
    return ANode(node, None, tuple(plain(c) for c in node.children))


# ---------------------------------------------------------------- TEXT

def label(n: PNode) -> str:
    on = (" on %s%s" % (n.relation, (" " + n.alias) if n.alias else "")) if n.relation else ""
    if n.kind in _SCANS_ON:
        return n.kind + on
    if n.kind in _INDEX_SCANS:
        return "%s%s using %s%s" % (n.kind, " Backward" if n.backward else "", n.index, on)
    if n.kind in _BITMAP_INDEX:
        return "%s on %s" % (n.kind, n.index)
    if n.kind == "Nested Loop":
        return "Nested Loop" + ("" if n.join_type in ("", "Inner") else " %s Join" % n.join_type)
    if n.kind == "Hash Join":
        return "Hash Join" if n.join_type in ("", "Inner") else "Hash %s Join" % n.join_type
    if n.kind == "Aggregate":
        return _AGG_NAMES.get(n.strategy, "Aggregate")
    if n.kind == "ModifyTable":
        return "%s%s" % (n.operation, on)
    return n.kind


def _head(n: PNode, a: Optional[Actual]) -> str:
    text = "%s  (cost=%.2f..%.2f rows=%.0f width=%d)" % (label(n), n.cost.startup, n.cost.total, n.rows, n.width)
    if a is not None:
        text += " (actual time=%.3f..%.3f rows=%.0f loops=%.0f)" % (a.start, a.end, a.rows, a.loops)
    return text


def _prop_lines(n: PNode, a: Optional[Actual]) -> List[str]:
    out = []
    for key, val in n.props:
        if key in _LIST_PROPS:
            out.append("%s: %s" % (key, ", ".join(val)))
        elif key == "Selected Partitions":
            out.append("Selected Partitions:  %s" % val)
        else:
            out.append("%s: %s" % (key, val))
        if key == "Filter" and a is not None and a.removed > 0:
            out.append("Rows Removed by Filter: %.0f" % a.removed)
        if key == "Sort Key" and a is not None:
            out.extend("%s: %s" % kv for kv in a.extra)
    return out


def text_lines(root: ANode) -> List[str]:
    out: List[str] = []
    _text(root, 0, out)
    return out


def _text(an: ANode, depth: int, out: List[str]) -> None:
    pad = "" if depth == 0 else " " * (6 * (depth - 1) + 2) + "->  "
    out.append(pad + _head(an.node, an.actual))
    ppad = " " * (6 * depth + 2)
    out.extend(ppad + line for line in _prop_lines(an.node, an.actual))
    for child in an.children:
        _text(child, depth + 1, out)


# ---------------------------------------------------------------- JSON / YAML(共用一份有序字段)

def _fields(an: ANode, parent_rel: str) -> List[Tuple[str, Any]]:
    n, a = an.node, an.actual
    f: List[Tuple[str, Any]] = [("Node Type", n.kind)]
    if n.kind == "Aggregate":
        f.append(("Strategy", n.strategy or "Plain"))
    if n.kind == "ModifyTable":
        f.append(("Operation", n.operation))
    if parent_rel:
        f.append(("Parent Relationship", parent_rel))
    if n.kind in _INDEX_SCANS:
        f.append(("Scan Direction", "Backward" if n.backward else "Forward"))
    if n.index:
        f.append(("Index Name", n.index))
    if n.relation:
        f.extend([("Relation Name", n.relation), ("Alias", n.alias or n.relation)])
    if n.kind in ("Nested Loop", "Hash Join", "Merge Join"):
        f.append(("Join Type", n.join_type or "Inner"))
    f.extend([("Startup Cost", round(n.cost.startup, 2)), ("Total Cost", round(n.cost.total, 2)),
              ("Plan Rows", int(round(n.rows))), ("Plan Width", int(n.width))])
    if n.kind in ("Nested Loop", "Hash Join", "Merge Join"):
        f.append(("Inner Unique", False))
    if a is not None:
        f.extend([("Actual Startup Time", round(a.start, 3)), ("Actual Total Time", round(a.end, 3)),
                  ("Actual Rows", int(round(a.rows))), ("Actual Loops", int(round(a.loops)))])
    for key, val in n.props:
        f.append((key, list(val) if key in _LIST_PROPS else val))
        if key == "Filter" and a is not None:
            f.append(("Rows Removed by Filter", int(round(a.removed))))
    return f


def _rels(an: ANode) -> List[str]:
    if an.node.kind in ("Nested Loop", "Hash Join", "Merge Join") and len(an.children) == 2:
        return ["Outer", "Inner"]
    return ["Outer"] * len(an.children)


def _json_node(an: ANode, parent_rel: str) -> Dict[str, Any]:
    out: Dict[str, Any] = dict(_fields(an, parent_rel))
    if an.children:
        out["Plans"] = [_json_node(c, r) for c, r in zip(an.children, _rels(an))]
    return out


def json_doc(root: ANode) -> List[Dict[str, Any]]:
    return [{"Plan": _json_node(root, "")}]


def _yaml_scalar(val: Any, key: str = "") -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if key in ("Startup Cost", "Total Cost"):
        return "%.2f" % val
    if key.startswith("Actual") and isinstance(val, float):
        return "%.3f" % val
    if isinstance(val, (int, float)):
        return "%d" % val if float(val).is_integer() else repr(val)
    return json.dumps(str(val), ensure_ascii=False)


def _yaml_node(an: ANode, parent_rel: str, indent: int, out: List[str], first_prefix: str) -> None:
    lines: List[str] = []
    for key, val in _fields(an, parent_rel):
        if isinstance(val, list):
            lines.append("%s: " % key)
            lines.extend("  - %s" % _yaml_scalar(v) for v in val)
        else:
            lines.append("%s: %s" % (key, _yaml_scalar(val, key)))
    if an.children:
        lines.append("Plans: ")
    pad = " " * indent
    out.append(first_prefix + lines[0])
    out.extend(pad + ln for ln in lines[1:])
    for child, rel in zip(an.children, _rels(an)):
        _yaml_node(child, rel, indent + 4, out, " " * (indent + 2) + "- ")


def yaml_text(root: ANode) -> str:
    out = ["- Plan: "]
    _yaml_node(root, "", 4, out, "    ")
    return "\n".join(out)
