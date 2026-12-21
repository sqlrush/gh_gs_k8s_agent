"""确证条件引了白名单「取数概况」行时,退回直接说它不是读数(v1.7.3 rc9,grounding.proof_errors 用)。

每次白名单取数都记一条「取数概况」(条目、参数、原始与结果行数,对象记「实例」)。模型常把它当「检查时刻」放进
time_match_ids,证据门原先按「别的对象的记录」退回、说「别的对象的读数放进 evidence_ids」,照做又被当无关记录退回。
引进确证条件时直接说它不是读数、请去掉;只在 evidence_ids 里的照旧。这句经 confirm_gaps 会进潜在根因的「还差」:
前半是事实,后半是写给提交者的(出口照删,见 answer-notes.js)。量级只引文字状态行时的提示见 magnitude_hint.py。
"""
from __future__ import annotations

from typing import Any

from . import readings

OVERVIEW_ROW = "%s 是白名单条目的取数概况（记的是参数和行数），不是读数"
OVERVIEW_DROP = "从确证条件里去掉，时间吻合、量级引同一次取数里的读数"


def is_overview(item: Any) -> bool:
    return readings.is_wl(item) and str(getattr(item, "metric", "") or "") == readings.WL_OVERVIEW


def overview_message(item: Any) -> str:
    return "%s：%s" % (OVERVIEW_ROW % item.id, OVERVIEW_DROP)
