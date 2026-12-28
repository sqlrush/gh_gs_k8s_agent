"""写作素材 · 首诊变更汇总里「未取数」的分项,本轮补取到了就照补取的写(v1.7.8)。

首诊的变更汇总(triage.changes,如「近 24 小时：DDL 8 项 ｜ 统计/回收更新 4 表 ｜ GUC 参数变化未取数」)是首诊那一刻的
采集状态;之后经 record 跑 gaussdb-changes、同一回溯窗口(「近 N 小时」相同)取到了某一类的项数时,素材原先仍照列旧汇总,
「变更核查范围」还写「仍待核对=GUC 参数变化」,回答于是把已经取到的写成没取到。这里在出素材前把这几个分项换成补取到的
项数(同一类记过几次取最后一次),返回新台账;原台账不动,证据门照旧按原台账核对。纯函数,不读写文件。
"""
from __future__ import annotations

import re
from dataclasses import replace
from typing import Any, Dict, Optional

from .ledger import EvidenceItem, EvidenceLedger

TRIAGE_SOURCE = "triage.changes"
RECORD_SOURCE = "record:gaussdb-changes"
MISSING = "未取数"
# 首诊汇总的分项名 →(gaussdb-changes 记下的指标名, 单位);与 triage.changes.count_summary、skillrecord.changes 一致
COUNTS = {"DDL": ("DDL 条数", "项"), "统计/回收更新": ("统计/回收更新表数", "表"), "GUC 参数变化": ("GUC 参数变化项数", "项")}
_BY_METRIC = {metric: name for name, (metric, _unit) in COUNTS.items()}
_HOURS = re.compile(r"^近\s*(\d+)\s*小时")


def _hours(text: Any) -> Optional[str]:
    m = _HOURS.match(str(text or "").strip())
    return m.group(1) if m else None


def _count(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if float(value).is_integer() and value >= 0 else None


def recorded_counts(ledger: EvidenceLedger, hours: str) -> Dict[str, int]:
    """同一回溯窗口(近 hours 小时)经 record 取到的各类项数,后记的覆盖先记的。"""
    found: Dict[str, int] = {}
    for it in ledger.items:
        name = _BY_METRIC.get(str(it.metric))
        usable = it.source == RECORD_SOURCE and it.kind == "measured" and it.confirmed
        n = _count(it.value)
        if name and usable and _hours(it.summary) == hours and n is not None:
            found[name] = n
    return found


def _refreshed_item(item: EvidenceItem, ledger: EvidenceLedger) -> EvidenceItem:
    hours = _hours(item.summary)
    if not hours or MISSING not in item.summary:
        return item
    summary = item.summary
    for name, n in recorded_counts(ledger, hours).items():
        summary = summary.replace(name + MISSING, "%s %d %s" % (name, n, COUNTS[name][1]))
    return item if summary == item.summary else replace(item, summary=summary)


def refreshed(ledger: EvidenceLedger) -> EvidenceLedger:
    """出素材用的台账:首诊变更汇总里补取到的分项换成项数;没有要换的返回同一份台账。"""
    items = tuple(_refreshed_item(it, ledger) if it.source == TRIAGE_SOURCE else it for it in ledger.items)
    return ledger if all(a is b for a, b in zip(items, ledger.items)) else replace(ledger, items=items)
