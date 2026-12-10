"""连接节点「估算行数接近两侧输入乘积」的判定 —— 疑似缺关联条件 / 笛卡尔积式连接(scan_plan 的一条通用规则)。

只读 EXPLAIN 的 TEXT 树形:节点行形如 `[->  ]名称  (cost=a..b rows=N width=W)`,子节点比父节点缩进更深;
属性行(Hash Cond / Filter …)不带 cost,不算节点。对每个 Nested Loop / Hash Join / Merge Join(含 Left / Full /
Semi / Anti 等变体与 Vector 前缀)取它两个**直接子节点**的估算行数 —— Hash Join 的内侧是 Hash 节点、Nested Loop 的
内侧常是 Materialize,它们的 rows 就是那一侧的输入行数;Nested Loop 内侧的 rows 是每次循环的行数,两侧相乘正是
笛卡尔积的规模。三条同时满足才报:
  · 连接估算行数 ≥ 两侧乘积 × CROSS_JOIN_RATIO(接近或超过乘积);
  · 两侧乘积 ≥ CROSS_JOIN_MIN_PRODUCT(两张小表互连,就算是笛卡尔积也无关紧要);
  · 连接估算行数 ≥ 较大一侧 × CROSS_JOIN_MIN_GROWTH(一侧只有寥寥几行时乘积比例天然很高,结果没有膨胀,是正常连接;
    Semi / Anti 连接结果不会多于外侧,也由这一条自然排除)。
命中后这份计划里其余节点的行数都是被放大后的结果:全表扫描、排序、哈希这些提示先降级,注明先排除缺关联条件。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from dataclasses import dataclass
from typing import Dict, List, Sequence, Tuple

CROSS_JOIN_KIND = "cross_join_suspect"
CROSS_JOIN_RATIO = 0.1                  # 连接估算行数 ≥ 两侧估算行数乘积的这个比例
CROSS_JOIN_MIN_PRODUCT = 10_000_000     # 两侧乘积至少这么大才值得报
CROSS_JOIN_MIN_GROWTH = 10              # 连接估算行数至少是较大一侧的这么多倍(结果确实膨胀了)

CROSS_JOIN_ADVICE = (
    "疑似缺关联条件 / 笛卡尔积式连接:连接结果的估算行数接近两侧输入估算行数的乘积。"
    "先核对这个连接的 Hash Cond / Merge Cond / Join Filter 与 SQL 里的关联条件是否齐全、写对"
    "(参与连接的每张表都应有与其他表的关联列);补齐或改正后再看计划,不要先据此建索引或调大内存。")
DEFER_ADVICE = (
    "先排除缺关联条件:本计划有疑似笛卡尔积式连接(见 cross_join_suspect),"
    "关联条件补齐后各节点的行数与计划都会变;在此之前不据此建索引或调参数。")

_NODE = re.compile(r"^(?P<pad>\s*)(?:->\s*)?(?P<label>\S.*?)\s+\(cost=[\d.]+\.\.[\d.]+\s+"
                   r"rows=(?P<rows>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)")
_JOIN = re.compile(r"(?i)^(?:vector\s+)?(?:sonic\s+)?(?:nested\s+loop|nest\s+loop|(?:hash|merge)\b.*\bjoin)\b")


@dataclass(frozen=True)
class _Node:
    col: int        # 节点名称起始列:子节点比父节点大
    label: str
    rows: float
    line: str       # 去掉首尾空白的原行


@dataclass(frozen=True)
class Suspect:
    line: str
    rows: float
    outer: float
    inner: float

    @property
    def product(self) -> float:
        return self.outer * self.inner


def _nodes(plan_text: str) -> Tuple[_Node, ...]:
    out = []
    for raw in (plan_text or "").split("\n"):
        m = _NODE.match(raw)
        if m:
            out.append(_Node(m.start("label"), m.group("label").strip(), float(m.group("rows")), raw.strip()))
    return tuple(out)


def _children(nodes: Sequence[_Node]) -> Dict[int, Tuple[int, ...]]:
    """按缩进还原父子关系:往前找最近一个名称起始列比自己小的节点当父节点。"""
    kids: Dict[int, List[int]] = {i: [] for i in range(len(nodes))}
    stack: List[int] = []
    for i, node in enumerate(nodes):
        while stack and nodes[stack[-1]].col >= node.col:
            stack.pop()
        if stack:
            kids[stack[-1]].append(i)
        stack.append(i)
    return {i: tuple(v) for i, v in kids.items()}


def _is_suspect(rows: float, outer: float, inner: float) -> bool:
    product = outer * inner
    return (product >= CROSS_JOIN_MIN_PRODUCT
            and rows >= product * CROSS_JOIN_RATIO
            and rows >= max(outer, inner) * CROSS_JOIN_MIN_GROWTH)


def suspects(plan_text: str) -> Tuple[Suspect, ...]:
    """计划里所有疑似缺关联条件的连接节点(自上而下);TEXT 树解析不出两个子节点的连接不判。"""
    nodes = _nodes(plan_text)
    kids = _children(nodes)
    out = []
    for i, node in enumerate(nodes):
        if not _JOIN.match(node.label) or len(kids[i]) < 2:
            continue
        outer, inner = nodes[kids[i][0]].rows, nodes[kids[i][1]].rows
        if _is_suspect(node.rows, outer, inner):
            out.append(Suspect(node.line, node.rows, outer, inner))
    return tuple(out)


def describe(s: Suspect) -> str:
    share = s.rows / s.product if s.product else 0.0
    ratio = "超过两侧乘积" if share >= 1 else f"约为两侧乘积的 {share:.0%}"
    return (f"{s.line} —— 连接估算 {s.rows:,.0f} 行,两侧输入估算 {s.outer:,.0f} × {s.inner:,.0f} = "
            f"{s.product:,.0f} 行,{ratio}")


__all__ = ["CROSS_JOIN_KIND", "CROSS_JOIN_RATIO", "CROSS_JOIN_MIN_PRODUCT", "CROSS_JOIN_MIN_GROWTH",
           "CROSS_JOIN_ADVICE", "DEFER_ADVICE", "Suspect", "suspects", "describe"]
