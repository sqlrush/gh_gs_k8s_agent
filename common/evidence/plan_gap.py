"""退回提示点名「对现象语句取执行计划」(v1.7.3 rc9,诊断脚本 _return_judgment 用)。

**为什么要有。** 根因落在索引、约束这类结构状态上时,状态读数只说明状态在,
连不上「它让语句变慢」:因果闭环缺的是现象语句的执行计划。证据门退回只说「可改交 potential」,模型常直接改交潜在根因。
这时把「对现象语句取执行计划」当作缺的那一条点名,改交潜在根因写成照做后仍取不到时的条件句
(与 sqltune_gap 同一套排法:缺口在前、条件句在后,最后一次机会用「先取数再提交」那句)。

**只在这几样都成立时给。** 问的是变慢、耗时;这次退回里有因果闭环一项;根因对象写的是索引 / 约束,或所引实测里点到
根因对象的记录讲的是索引 / 约束;台账里没有点到根因对象的执行计划;离收尾还够取一次计划再提交一次
(重试窗口外加 PLAN_SECONDS)。纯函数。
"""
from __future__ import annotations

import re
from typing import Any, Iterable, List, Optional, Sequence

from .grounding import item_text, mentions
from .proof_combo import ProofGap

PLAN_SECONDS = 20.0          # 取一次执行计划并记账大约要的秒数(与跑一次调优同量级)
PLAN_GAP_HINT = ("根因落在 %s 的索引 / 约束状态上，台账里还没有现象语句的执行计划，连不上它和变慢这一环。"
                 "下一步：用 gaussdb-sqltune 带 `--ledger <本轮台账> --sql-stdin` 对现象语句取执行计划"
                 "（计划与索引目录会记进台账），再提交。")

_SLOW = re.compile(r"慢|耗时|卡顿|响应时间")
_STRUCTURE = re.compile(r"索引|约束|外键|主键|index|idx|constraint|conname|contype", re.I)
_PLAN_SOURCE = re.compile(r"sqltune|explain", re.I)
_NAME = re.compile(r"[A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)?")
_MIN_NAME = 3


def _measured(items: Iterable[Any]) -> List[Any]:
    return [it for it in items if getattr(it, "kind", "") == "measured" and getattr(it, "confirmed", True)]


def _names(obj: str) -> List[str]:
    """根因对象里的标识符(「模式.对象」另补不带模式的写法);索引、约束这类词本身不算。"""
    found = []
    for name in _NAME.findall(str(obj or "")):
        if len(name) < _MIN_NAME or _STRUCTURE.fullmatch(name):
            continue
        found += [name, name.rsplit(".", 1)[-1]] if "." in name else [name]
    return list(dict.fromkeys(found))


def _names_root(obj: str, item: Any) -> bool:
    text = item_text(item)
    return any(mentions(text, name) for name in _names(obj))


def _is_plan(item: Any) -> bool:
    return bool(_PLAN_SOURCE.search(str(getattr(item, "source", "") or ""))
                or "计划" in str(getattr(item, "category", "") or ""))


def structural_object(items: Sequence[Any], cited: Sequence[str], primary: Sequence[str]) -> Optional[str]:
    """根因对象里第一个落在索引 / 约束状态上、台账里又没有点到它的执行计划的;没有时为 None。"""
    measured = _measured(items)
    rows = [it for it in measured if it.id in set(cited)]
    plans = [it for it in measured if _is_plan(it)]
    for obj in (str(o or "").strip() for o in primary):
        if not _names(obj) or any(_names_root(obj, plan) for plan in plans):
            continue
        if _STRUCTURE.search(obj) or any(_names_root(obj, it) and _STRUCTURE.search(it.metric + " " + it.summary)
                                         for it in rows):
            return obj
    return None


def gap(ledger: Any, primary: Sequence[str], cited: Sequence[str], violations: Sequence[Any],
        seconds_left: float, window: float) -> Optional[ProofGap]:
    """够时间、问的是变慢、退回里有因果闭环一项时点名对现象语句取计划;否则 None(调用方照旧只给改交潜在根因的说明)。"""
    if seconds_left < window + PLAN_SECONDS or not _SLOW.search(str(getattr(ledger, "query_text", "") or "")):
        return None
    if not any(str(getattr(v, "field", "")).endswith("chain_closed_ids") for v in violations):
        return None
    items = list(getattr(ledger, "items", ()) or ())
    obj = structural_object(items, cited, primary)
    if obj is None:
        return None
    rows = [it for it in _measured(items) if it.id in set(cited) and _names_root(obj, it)]
    return ProofGap((PLAN_GAP_HINT % obj,), tuple(rows[:1]))
