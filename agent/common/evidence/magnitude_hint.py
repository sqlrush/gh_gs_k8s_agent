"""已确证根因的量级只引了没有数字的白名单状态行时,退回提示点名同一次取数里的计数读数(v1.7.3 rc9,诊断脚本 _return_judgment 用)。

白名单一行没有数值列时整行记一条(t / f、定义文字这类),量级条件只引这种行时过不了。同一次取数(同一条目、同一时刻)里
有与根因对象相关、取值大于 0 的计数读数时,点名它们可放进 magnitude_ids;只点名证据门认得是同一对象的读数(否则照做又按
别的对象退回),一条都没有就不提示。只在退回里给,不进写作素材。
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, List, Sequence

from . import readings
from .condition_rows import is_overview
from ..skillrecord.whitelist import ROW_METRIC

MAGNITUDE_HINT = "%s 的量级：%s 是没有数字的状态行，证明不了量级；同一次取数里的计数读数 %s 可放进 magnitude_ids。"
MAX_COUNTS = 3

_NUMBER = re.compile(r"[+-]?\d+(?:\.\d+)?")
_HINT_ERRORS = (AttributeError, KeyError, TypeError, ValueError, IndexError)   # 提示只是辅助:出错只记日志,退回本身不变
_LOG = logging.getLogger(__name__)


def _text_row(item: Any) -> bool:
    return readings.is_wl(item) and str(getattr(item, "metric", "") or "") == ROW_METRIC


def _positive(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return value > 0
    text = str(value or "").strip().replace(",", "")
    return bool(_NUMBER.fullmatch(text)) and float(text) > 0


def count_readings(rows: Sequence[Any], items: Sequence[Any], related: Callable[[Any], bool]) -> List[Any]:
    """与 rows 同一次取数、取值大于 0 的计数读数(取数概况、文字行除外),related 认得的才算;按台账顺序最多 MAX_COUNTS 条。"""
    found = [it for it in items if it.kind == "measured" and it.confirmed and readings.is_wl(it)
             and not is_overview(it) and not _text_row(it) and _positive(it.value)
             and any(readings.same_run(row, it) for row in rows) and related(it)]
    return found[:MAX_COUNTS]


def _root_hint(index: int, root: Any, ledger: Any) -> str:
    from .grounding import _associated, _size_proof, entries     # 证据门的同一套判法(grounding 引用本模块,延迟导入)
    check = root.confirm_check
    rows = entries(check.magnitude_ids, ledger)
    if not rows or not all(_text_row(it) for it in rows) or any(_size_proof(it) for it in rows):
        return ""
    witnesses = entries(root.evidence_ids, ledger) + entries(check.exists_ids, ledger)
    counts = count_readings(rows, ledger.items, lambda it: _associated(root, it, witnesses))
    if not counts:
        return ""
    shown = "、".join("%s（%s = %s）" % (it.id, it.metric, it.value) for it in counts)
    return MAGNITUDE_HINT % (root.id or "RC%d" % (index + 1), "、".join(it.id for it in rows), shown)


def magnitude_hints(judgment: Any, ledger: Any) -> List[str]:
    """已确证根因的量级只引了文字状态行时,点名同一次取数里可用的计数读数;核对出错时只记日志、不给提示。"""
    if getattr(judgment, "status", "") != "confirmed":
        return []
    try:
        lines = [_root_hint(i, root, ledger) for i, root in enumerate(judgment.confirmed_root_causes())]
    except _HINT_ERRORS:
        _LOG.debug("量级提示的核对失败", exc_info=True)
        return []
    return [line for line in lines if line]
