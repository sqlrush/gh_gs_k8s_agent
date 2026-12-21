"""计划条件里调用的自定义函数 → 台账读数(v1.7.3):易变性、每次执行的调用次数(取得到时)。

**为什么要有。** 计划风险里只记了条件行原文(condition_udf);「函数没声明易变性、按 VOLATILE 逐行求值」「每次执行调用
多少次」这两句讲机制的话在台账里没有读数,写作时会被证据门删掉。这里只按读数下判断,判断不了的照实写「未取到」:

- 易变性(对象是函数):
  · 函数出现在索引条件(Index Cond / Recheck Cond)里:优化器只拿不含 VOLATILE 函数的表达式当索引条件 → 「不是 volatile」;
  · 出现在过滤类条件里、参数全是常量却仍以函数调用留在计划里:IMMUTABLE 函数在生成计划时会被折叠成常量 →
    「不是 immutable」(VOLATILE 或 STABLE;没声明易变性时默认 VOLATILE);
  · 其余(参数里有绑定参数 $n 或列):计划看不出 → 「未取到」,并写明去哪里查(pg_proc.provolatile)。
- 每次执行调用次数:只有实际执行过的计划(EXPLAIN ANALYZE)算得出。过滤条件对节点处理的每一行求值一次,
  次数 = (节点实际行数 + Rows Removed by Filter) × loops;条件里还有 AND / OR 时前面的条件可能先把行筛掉,
  记成「上限」。估算计划不算,不猜。
函数名、条件写法都取自计划原文,这里不认任何具体对象。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .. import plan_udf
from .base import INSTANCE, Scope, item, object_metric, truncate

CATEGORY = "计划条件里的自定义函数"
VOLATILITY_METRIC = "易变性"
CALLS_METRIC = "每次执行调用次数"
CALLS_CAP_METRIC = "每次执行调用次数上限"

NOT_VOLATILE = "不是 volatile（immutable 或 stable）"
NOT_IMMUTABLE = "不是 immutable（volatile 或 stable；没声明易变性时默认 volatile）"
UNKNOWN = "未取到"
BASIS_INDEX = "（依据：函数出现在索引条件里，优化器只拿不含 VOLATILE 函数的表达式当索引条件）"
BASIS_FOLD = ("（依据：参数全是常量，函数调用仍原样留在过滤条件里；IMMUTABLE 函数在生成计划时会被折叠成常量。"
              "VOLATILE / STABLE 函数在过滤条件里对节点处理的每一行各求值一次）")
BASIS_UNKNOWN = ("（计划里的参数不全是常量，看不出声明；pg_proc.provolatile 是 i / s / v，没声明时默认 v 即 VOLATILE，"
                 "VOLATILE / STABLE 函数在过滤条件里逐行求值）")
BASIS_CALLS = "（按实际执行的计划推算：(节点实际行数 %s + 过滤掉的行数 %s) × loops %s，节点 %s）"
BASIS_CAP = "；过滤条件里还有别的条件，前面的条件可能先把行筛掉，所以是上限"

_INDEX_COND = re.compile(r"^\s*(?:->\s*)?(?:index cond|recheck cond)\s*:", re.I)
_PER_ROW_COND = re.compile(r"^\s*(?:->\s*)?(?:filter|join filter)\s*:", re.I)
_REMOVED = re.compile(r"^\s*rows removed by (?:join )?filter\s*:\s*(\d+)", re.I)
_NODE = re.compile(r"\(cost=[\d.]+\.\.[\d.]+ rows=\d+ width=\d+\)")
_ACTUAL = re.compile(r"\(actual time=[\d.]+\.\.[\d.]+ rows=(?P<rows>\d+) loops=(?P<loops>\d+)\)")
_CAST = r"(?:\s*::\s*(?:\"[^\"]+\"|[a-z_][\w ]*?)(?:\(\d+(?:\s*,\s*\d+)?\))?(?:\[\])?)*"
_CONST = re.compile(r"^(?:'(?:[^']|'')*'|-?\d+(?:\.\d+)?(?:e[+-]?\d+)?|null|true|false)%s$" % _CAST, re.I)
_LOGIC = re.compile(r"\s(?:AND|OR)\s")


def _call_args(line: str, func: str) -> Optional[List[str]]:
    """条件行里 func(…) 的顶层参数原文;找不到配对括号返回 None。"""
    m = re.search(r"(?<![\w.$])%s\s*\(" % re.escape(func), line, re.I)
    if not m:
        return None
    depth, start, args, quoted = 1, m.end(), [], False
    for pos in range(m.end(), len(line)):
        ch = line[pos]
        if ch == "'":
            quoted = not quoted
        elif quoted:
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                args.append(line[start:pos])
                return [a.strip() for a in args if a.strip()]
        elif ch == "," and depth == 1:
            args.append(line[start:pos])
            start = pos + 1
    return None


def _unwrap(arg: str) -> str:
    text = arg.strip()
    while text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    return text


def constant_args(line: str, func: str) -> bool:
    """func 在这一行里的参数是不是全是常量(字面量,可带类型转换);没有参数也算。"""
    args = _call_args(line, func)
    return args is not None and all(_CONST.match(_unwrap(a)) for a in args)


def volatility(line: str, func: str) -> Tuple[str, str]:
    """(读数, 依据):按函数所在的条件类别与参数判断,见模块说明。"""
    if _INDEX_COND.match(line):
        return NOT_VOLATILE, BASIS_INDEX
    if constant_args(line, func):
        return NOT_IMMUTABLE, BASIS_FOLD
    return UNKNOWN, BASIS_UNKNOWN


def _node_calls(lines: Sequence[str], at: int) -> Optional[Tuple[str, int, str]]:
    """第 at 行(过滤条件)所属节点的实际求值次数:(指标, 次数, 依据);不是实际执行的计划返回 None。"""
    if not _PER_ROW_COND.match(lines[at]):
        return None
    head = next((i for i in range(at - 1, -1, -1) if _NODE.search(lines[i])), None)
    actual = _ACTUAL.search(lines[head]) if head is not None else None
    if actual is None:
        return None
    removed = 0
    for line in lines[at + 1:]:
        if _NODE.search(line):
            break
        m = _REMOVED.match(line)
        if m:
            removed = int(m.group(1))
            break
    rows, loops = int(actual.group("rows")), int(actual.group("loops"))
    capped = bool(_LOGIC.search(lines[at]))
    op = truncate(lines[head].split("(cost=")[0].strip().lstrip("->").strip(), 40)
    basis = BASIS_CALLS % (rows, removed, loops, op)
    return (CALLS_CAP_METRIC if capped else CALLS_METRIC, (rows + removed) * loops,
            basis[:-1] + BASIS_CAP + "）" if capped else basis)


def _note(metric: str, value: Any, objects: Sequence[str], scope: Scope, source: str, extra: str) -> Dict[str, Any]:
    objs = list(dict.fromkeys(str(o) for o in objects if str(o).strip() and str(o) != INSTANCE)) or [INSTANCE]
    summary = "%s，%s：%s = %s%s" % (scope.label, CATEGORY, object_metric(objs, metric), value, extra)
    return item(source, CATEGORY, metric, value, objs, scope, summary)


def items(plan: Any, objects: Sequence[str], scope: Scope, source: str) -> List[Dict[str, Any]]:
    """计划里每个条件调用的自定义函数(同一函数只取第一次出现):易变性一条,实际执行过的计划再加调用次数一条。"""
    lines = str(plan or "").splitlines()
    out: List[Dict[str, Any]] = []
    for func, cond in plan_udf.condition_calls("\n".join(lines)):
        at = next(i for i, raw in enumerate(lines) if raw.strip() == cond)
        who = [func] + list(objects)
        value, basis = volatility(cond, func)
        out.append(_note(VOLATILITY_METRIC, value, who, scope, source, basis))
        calls = _node_calls(lines, at)
        if calls:
            out.append(_note(calls[0], calls[1], who, scope, source, calls[2]))
    return out
