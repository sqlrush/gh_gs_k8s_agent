"""执行计划条件里调用的自定义函数(v1.7.3 rc5)。

计划的 Filter / Index Cond / Join Filter 等条件里出现「模式名.函数名(」:没声明易变性的函数按 VOLATILE 处理,
条件每处理一行就求值一次,函数体里的语句跟着按行执行;参数是常量或绑定参数时,本可以在语句外算一次。
系统模式(pg_catalog 等)与内置包(dbe_*、pkg_*)里的函数不算。sqltune 据此给确定性发现,
按实测补查知识库(triage/kb_requery)据此认「过滤条件调用自定义函数」这个现象。
"""
from __future__ import annotations

import re
from typing import List, Tuple

SYSTEM_SCHEMAS = r"pg_catalog|information_schema|dbe_\w+|pkg_\w+|sys|db4ai|snapshot|dbe_perf|cstore|pg_toast"
CONDITION = r"(?:filter|where|index cond|join filter|recheck cond|hash cond|merge cond)"
_CALL = r"(?<![\w.$])(?!(?:%s)\.)([a-z_][a-z0-9_$]*\.[a-z_][a-z0-9_$]*)\s*\(" % SYSTEM_SCHEMAS
# 一行文字里「条件 … 模式名.函数名(」;摘要、计划原文都能用
IN_CONDITION = re.compile(CONDITION + r"\b[^\n]{0,400}?" + _CALL, re.I)
_CONDITION_LINE = re.compile(r"^\s*(?:->\s*)?" + CONDITION + r"\s*:", re.I)
_CALLS = re.compile(_CALL, re.I)


def condition_calls(plan_text: str) -> List[Tuple[str, str]]:
    """计划里每个条件行调用的自定义函数:[(函数名(小写), 条件行原文)],同一函数只取第一次出现。"""
    seen, out = set(), []
    for line in str(plan_text or "").splitlines():
        if not _CONDITION_LINE.match(line):
            continue
        for name in _CALLS.findall(line):
            key = name.lower()
            if key not in seen:
                seen.add(key)
                out.append((key, line.strip()))
    return out
