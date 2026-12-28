"""潜在根因「还差什么」的默认说法(v1.7.7 P4b)。

判断里没写 missing 时,「待人工确认」原先一律写「另一类独立来源的证据（比如平台侧的记录）」;
平台记录本次已经取到、根因也引了,照样这么写,读者以为平台侧没查。这里按缺的确证条件写具体说法:
  · 四个确证条件里没有实测支撑的,逐条写成读者能懂的话(不写字段名);
  · 四条都有实测时,用四条件核对给出的缺口说明(只留不带内部用语的部分,public_gaps);
  · 来源类别只提台账里一条都没有的(平台侧 / 库内),已取得的来源不出现在缺口里。
"""
from __future__ import annotations

import re
from typing import Any, List

CONDITION_LABELS = (("exists_ids", "这个对象确实出现这一现象的读数"),
                    ("time_match_ids", "现象发生时间与故障时段对得上的读数"),
                    ("magnitude_ids", "它在问题里占多大分量的读数"),
                    ("chain_closed_ids", "把它和用户看到的现象直接连起来的读数"))
ABSENT_CLASS = {"api": "平台侧的记录（告警、监控曲线或节点状态）", "sql": "库内的实测读数"}
FALLBACK = "把它和用户看到的现象直接连起来的读数"
MAX_PARTS = 3
_LEAD = re.compile(r"^(?:还)?(?:需要|缺少?|差)")


def condition_gaps(rc: Any, ledger: Any) -> List[str]:
    """没有实测支撑的确证条件(读者能懂的说法)。"""
    measured = set(ledger.measured_confirmed_ids())
    return [label for key, label in CONDITION_LABELS if not measured.intersection(getattr(rc.confirm_check, key))]


def absent_classes(ledger: Any) -> List[str]:
    """台账里一条实测都没有的来源类别(管控接口 / 库内 SQL)。"""
    from ..inspect.factlog import source_kind
    present = {source_kind(it) for it in ledger.items if it.kind == "measured" and it.confirmed}
    return [text for kind, text in ABSENT_CLASS.items() if kind not in present]


def template_gap_stale(missing: Any, ledger: Any) -> bool:
    """缺口正是巡检首诊模板预填的那句(triage.summary.INSPECT_MISSING「只有库内实测一类来源…」),而台账里已有管控接口
    实测(v1.7.8):模板在首诊时生成,之后补到了库外来源,照抄提交(含修正机会用完后按预填块收尾)这句就不对了。"""
    from ..triage.summary import INSPECT_MISSING
    return " ".join(str(missing or "").split()) == INSPECT_MISSING and ABSENT_CLASS["api"] not in absent_classes(ledger)


def _proof_gaps(rc: Any, ledger: Any) -> List[str]:
    from . import public_gaps
    from .grounding import proof_errors
    try:
        return [public_gaps.public(detail) for _, detail in proof_errors(rc, ledger)]
    except (AttributeError, KeyError, TypeError, ValueError):
        return []


def default_missing(rc: Any, ledger: Any) -> str:
    """判断里没写 missing 时的「还需要」。"""
    parts = absent_classes(ledger) + condition_gaps(rc, ledger)
    if not parts:
        parts = _proof_gaps(rc, ledger)
    parts = [_LEAD.sub("", p.strip(" 。；")) for p in dict.fromkeys(parts) if p and p.strip(" 。；")]
    parts = [p for p in parts if p]
    return "、".join(parts[:MAX_PARTS]) if parts else FALLBACK
