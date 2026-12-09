"""从 SQL 文本数出不分组聚合里有几个聚合函数 —— cost_agg 按个数收费。

EXPLAIN (FORMAT JSON) 不带 VERBOSE 时计划里没有输出列，聚合个数只能从 SQL 文本数。
数不准的形态一律拒绝（返回 None 和原因），由调用方判未建模：

  - 子查询 / UNION（不止一个 SELECT）：数到的聚合分不清属于哪个聚合节点；
  - GROUP BY：不是普通聚合；HAVING：条件另按行收费；
  - DISTINCT / ORDER BY 聚合、FILTER、WITHIN GROUP、窗口函数：另有排序或别的代价。

自定义聚合函数数不到（名字不在下表里），所以用到它的估算置 approximate，由校准闸裁决。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from typing import Optional, Tuple

_AGGREGATES = ("count", "sum", "avg", "min", "max", "stddev", "stddev_pop", "stddev_samp",
               "variance", "var_pop", "var_samp", "bool_and", "bool_or", "every",
               "bit_and", "bit_or", "string_agg", "array_agg", "listagg", "median")
_AGG_CALL = re.compile(r"\b(%s)\s*\(" % "|".join(_AGGREGATES), re.I)
# 有最终函数的内置聚合(openGauss pg_aggregate.h 的 aggfinalfn 不是 '-'):cost_agg 每个一次性收 procost × cpu_operator_cost。
# sum / count / min / max / bool_* / bit_* / every 没有最终函数 —— openGauss 的 sum(numeric) 是 numeric_add 直接累加。
_WITH_FINAL_FUNCTION = frozenset({"avg", "stddev", "stddev_pop", "stddev_samp", "variance", "var_pop",
                                  "var_samp", "string_agg", "array_agg", "listagg", "median"})
_REFUSALS = (
    (r"\bgroup\s+by\b", "有 GROUP BY，不是普通聚合"),
    (r"\bhaving\b", "有 HAVING，条件另按行收费，公式没覆盖"),
    (r"\bover\s*\(", "有窗口函数"),
    (r"\bfilter\s*\(", "聚合带 FILTER"),
    (r"\bwithin\s+group\b", "有 WITHIN GROUP 聚合"),
)
_COMMENTS = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_LITERALS = re.compile(r"'(?:[^']|'')*'")


def plain_aggregate_count(sql_text: str) -> Tuple[Optional[int], str]:
    """返回 (聚合个数, "")；数不准时返回 (None, 原因)。"""
    text = _LITERALS.sub("''", _COMMENTS.sub(" ", sql_text or "")).lower()
    if not text.strip():
        return None, "没有拿到 SQL 文本"
    if len(re.findall(r"\bselect\b", text)) != 1:
        return None, "SQL 里有子查询或多个 SELECT，数到的聚合分不清属于哪个聚合节点"
    for pattern, why in _REFUSALS:
        if re.search(pattern, text):
            return None, why
    select_list = _select_list(text)
    calls = list(_AGG_CALL.finditer(select_list))
    if not calls:
        return None, "SQL 文本里数不出聚合函数（可能是自定义聚合）"
    for call in calls:
        args = _call_args(select_list, call.end() - 1)
        if re.match(r"\s*distinct\b", args) or re.search(r"\border\s+by\b", args):
            return None, "带 DISTINCT / ORDER BY 的聚合要先排序，公式没覆盖"
    return len(calls), ""


def final_function_count(sql_text: str) -> int:
    """选择列表里有最终函数的聚合个数(只认上表的内置聚合;自定义聚合数不到,由 approximate 兜着)。"""
    text = _LITERALS.sub("''", _COMMENTS.sub(" ", sql_text or "")).lower()
    if not re.search(r"\bselect\b", text):
        return 0
    return sum(1 for call in _AGG_CALL.finditer(_select_list(text)) if call.group(1) in _WITH_FINAL_FUNCTION)


def _select_list(text: str) -> str:
    """SELECT 与最外层 FROM 之间的那段（extract(x from y) 这类括号里的 FROM 不算）。"""
    start = re.search(r"\bselect\b", text).end()
    depth = 0
    for i in range(start, len(text)):
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and re.match(r"from\b", text[i:]) and not re.match(r"\w", text[i - 1]):
            return text[start:i]
    return text[start:]


def _call_args(text: str, open_paren: int) -> str:
    depth = 0
    for i in range(open_paren, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return text[open_paren + 1:i]
    return text[open_paren + 1:]
