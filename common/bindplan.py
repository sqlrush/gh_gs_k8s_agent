"""语句带绑定参数($n)时的通用计划提示(v1.7.3)。

**为什么要有。** 应用用预编译方式执行(PBE)的语句,执行若干次后数据库可能改用缓存的通用计划(generic plan):
规划时不看绑定值,`列 = $n` 按平均选择率估。绑定列取值倾斜、应用恰好绑定高频值时行数被大幅低估,统计信息一刷新,
计划就可能在哈希连接与嵌套循环之间翻。只看「统计信息刚更新、计划变了」,模型就把根因写成统计信息更新,
漏掉通用计划不看绑定值这一层。这里只在读数里确实有 $n、且(行数低估处)确实低估时提示,并写明是待验证的机制。
诊断取证的语句号查法与 gaussdb-sqltune 的通用计划倾斜检查(genericskew.py)口径一致。
"""
from __future__ import annotations

import re
from typing import Any

_BIND = re.compile(r"(?<![\w$])\$\d+(?!\d)")
_STRING_LIT = re.compile(r"'(?:''|[^'])*'")

HINT = ("语句带绑定参数（$n）：应用以预编译方式执行时，同一语句执行若干次后可能改用缓存的通用计划（generic plan）。"
        "通用计划规划时不看绑定值，`列 = $n` 按平均选择率估算；绑定列取值倾斜、应用恰好绑定高频值时行数会被大幅低估，"
        "统计信息一刷新计划就可能在哈希连接与嵌套循环之间翻。这是待验证的机制，不是结论：用 gaussdb-sqltune 按语句号查"
        "（执行历史里各次计划的估算与实际行数、通用计划遇上倾斜列的检查），或在测试库分别用定制计划"
        "（会话级 plan_cache_mode = force_custom_plan，或 hint use_cplan）与通用计划（hint use_gplan）执行对照。")
MISESTIMATE_NOTE = ("语句带绑定参数 $n：若这次走的是通用计划（generic plan），规划时不看绑定值、按平均选择率估算，"
                    "绑定高频值时就会这样低估 —— 待核实，对比通用计划与定制计划（plan_cache_mode、hint use_cplan / use_gplan）")


def has_bind(sql: Any) -> bool:
    """语句文本(去掉字符串字面量后)里有没有绑定参数 $n。"""
    return bool(_BIND.search(_STRING_LIT.sub("''", str(sql or ""))))
