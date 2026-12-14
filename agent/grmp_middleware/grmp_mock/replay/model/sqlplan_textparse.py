"""把世界里手写的 EXPLAIN 文本(sqls[].plan / sqls[].plans[].text,执行历史家族的写法,或 plans 小节的 text 写法)
解析成计划树,这样 EXPLAIN 的 JSON / YAML 与执行历史里的计划同出一源。认不出的行按属性行处理,不报错。
"""
from __future__ import annotations

import re
from typing import List, Optional, Tuple

from .sqlplan_cost import Cost
from .sqlplan_nodes import PNode

_HEAD = re.compile(r"^(?P<pad>\s*)(?:->\s+)?(?P<label>.+?)\s+\(cost=(?P<c0>[\d.]+)\.\.(?P<c1>[\d.]+)\s+rows=(?P<rows>\d+)"
                   r"\s+width=(?P<w>\d+)\)(?:\s+\(actual[^)]*\))?\s*$")
_PROP = re.compile(r"^\s*(?P<key>[A-Z][A-Za-z ]+?):\s+(?P<val>.*)$")
_LIST_PROPS = ("Sort Key", "Group By Key")
_AGG = {"Aggregate": "Plain", "GroupAggregate": "Sorted", "HashAggregate": "Hashed"}


def _label(label: str) -> dict:
    m = re.match(r"^(?P<kind>(?:Partitioned )?Index(?: Only)? Scan)(?P<back> Backward)? using (?P<idx>\S+) on (?P<rel>\S+)"
                 r"(?: (?P<alias>\S+))?$", label)
    if m:
        return {"kind": m.group("kind"), "backward": bool(m.group("back")), "index": m.group("idx"),
                "relation": m.group("rel"), "alias": m.group("alias") or ""}
    m = re.match(r"^(?P<kind>(?:Partitioned )?Bitmap Index Scan) on (?P<idx>\S+)$", label)
    if m:
        return {"kind": m.group("kind"), "index": m.group("idx")}
    m = re.match(r"^(?P<kind>(?:Partitioned )?(?:Seq Scan|Bitmap Heap Scan)) on (?P<rel>\S+)(?: (?P<alias>\S+))?$", label)
    if m:
        return {"kind": m.group("kind"), "relation": m.group("rel"), "alias": m.group("alias") or ""}
    m = re.match(r"^(?P<op>Insert|Update|Delete) on (?P<rel>\S+)(?: (?P<alias>\S+))?$", label)
    if m:
        return {"kind": "ModifyTable", "operation": m.group("op"), "relation": m.group("rel"),
                "alias": m.group("alias") or ""}
    m = re.match(r"^(?P<kind>Nested Loop|Hash|Merge)(?: (?P<jt>Left|Semi|Anti|Right|Full))?(?: Join)?$", label)
    if m and label not in ("Hash",):
        kind = "Nested Loop" if m.group("kind") == "Nested Loop" else "%s Join" % m.group("kind")
        return {"kind": kind, "join_type": m.group("jt") or "Inner"}
    if label in _AGG:
        return {"kind": "Aggregate", "strategy": _AGG[label]}
    return {"kind": label}


def _prop(key: str, val: str):
    if key in _LIST_PROPS:
        return tuple(x.strip() for x in val.split(","))
    if key == "Iterations" and val.isdigit():
        return int(val)
    return val.strip()


def parse(text: str) -> Optional[PNode]:
    """EXPLAIN 文本 → 计划树(首行可带 "Datanode Name:" 行)。解析不出任何节点返回 None。"""
    items: List[Tuple[int, dict, list]] = []
    for line in (text or "").splitlines():
        if not line.strip() or line.startswith("Datanode Name:"):
            continue
        m = _HEAD.match(line)
        if m:
            info = _label(m.group("label").strip())
            info.update(cost=Cost(float(m.group("c0")), float(m.group("c1"))), rows=float(m.group("rows")),
                        width=int(m.group("w")))
            items.append((len(m.group("pad")), info, []))
            continue
        pm = _PROP.match(line)
        if pm and items and not pm.group("key").startswith("Rows Removed") and pm.group("key") != "Sort Method":
            items[-1][2].append((pm.group("key"), _prop(pm.group("key"), pm.group("val"))))
    if not items:
        return None
    node, _rest = _build(items, 0)
    return node


def _build(items: List[Tuple[int, dict, list]], i: int) -> Tuple[PNode, int]:
    depth, info, props = items[i]
    kids, j = [], i + 1
    while j < len(items) and items[j][0] > depth:
        child, j = _build(items, j)
        kids.append(child)
    fields = {k: v for k, v in info.items() if k not in ("cost", "rows", "width", "kind")}
    return PNode(info["kind"], info["cost"], info["rows"], info["width"], props=tuple(props), children=tuple(kids),
                 **fields), j
