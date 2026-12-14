"""Fact → 证据台账条目(设计 §3.3 末段:分析与平台探查的产出由编排层统一记账)。

- 本次实测的 Fact 记成 measured / confirmed 条目:category 固定为 inspect,metric 存槽名,source 保留
  "api:<登记名>" / "sql:<脚本名>",正文引用库外数据时据此注明平台接口;
- 触发方声称、待核实的 Fact(claimed)不进台账 —— 台账里的条目都能当证据引用,声称的东西不能;
  它们写进 state.json 的 claims,回执和正文里以「待核实」出现。
- 台账条目的独立来源类别:source 以 "api:" 开头算管控接口,其余(库内白名单脚本、首诊)算库内 SQL。
"""
from __future__ import annotations

import json
from typing import Any, Iterable, List, Mapping, Sequence, Tuple

from ..evidence.ledger import EvidenceItem, EvidenceLedger, append_items
from .facts import SOURCE_API, SOURCE_SQL, Fact
from .slots import INSPECT_CATEGORY

MAX_VALUE_BYTES = 4096         # 单条 value 落盘上限:平台原始行很长,台账只留够写作引用的部分
API_PREFIX = SOURCE_API + ":"


def _jsonable(values: Mapping[str, Any]) -> Any:
    """转成可 JSON 落盘的形态;超长时只留条数与接口名(原始行在 values.rows 里,截掉不影响结论引用摘要)。"""
    try:
        text = json.dumps(dict(values), ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return {"note": "取数结果无法序列化，只保留摘要"}
    if len(text.encode("utf-8")) <= MAX_VALUE_BYTES:
        return json.loads(text)
    kept = {k: v for k, v in dict(values).items() if k != "rows"}
    return {**json.loads(json.dumps(kept, ensure_ascii=False, default=str)), "truncated": True}


def item_of(fact: Fact) -> EvidenceItem:
    """values 里有 objects(如归因记录点名的备份 id)时记成条目的对象,证据门按它核对根因所指对象。"""
    objects = tuple(str(o) for o in (fact.values.get("objects") or ()) if str(o).strip())
    return EvidenceItem(id="", source=fact.source, summary=fact.summary, kind="measured",
                        category=INSPECT_CATEGORY, metric=fact.slot, value=_jsonable(fact.values),
                        confirmed=True, ts=fact.at, objects=objects)


def measured(facts: Iterable[Fact]) -> Tuple[Fact, ...]:
    return tuple(f for f in facts if not f.claimed)


def claimed(facts: Iterable[Fact]) -> Tuple[Fact, ...]:
    return tuple(f for f in facts if f.claimed)


def record(ledger: EvidenceLedger, facts: Sequence[Fact]) -> Tuple[EvidenceLedger, Tuple[str, ...]]:
    """把实测事实追加进台账,返回(新台账, 新条目编号)。同一来源同一摘要已在台账里的不重复记。"""
    seen = {(it.source, it.summary) for it in ledger.items}
    fresh: List[Fact] = []
    for fact in measured(facts):
        key = (fact.source, fact.summary)
        if key not in seen:
            seen.add(key)
            fresh.append(fact)
    if not fresh:
        return ledger, ()
    updated = append_items(ledger, [item_of(f) for f in fresh])
    return updated, tuple(it.id for it in updated.items[len(ledger.items):])


def claim_dict(fact: Fact) -> dict:
    return {"source": fact.source, "slot": fact.slot, "summary": fact.summary, "at": fact.at}


def source_kind(item: Any) -> str:
    """台账条目的独立来源类别:管控接口(api)或库内 SQL(sql)。"""
    return SOURCE_API if str(getattr(item, "source", "")).startswith(API_PREFIX) else SOURCE_SQL


def kinds_of(items: Iterable[Any]) -> Tuple[str, ...]:
    """一组台账条目里实测、已确认的独立来源类别(根因至少两类才写「确证」,设计 §3.7 第 4 条)。"""
    return tuple(sorted({source_kind(it) for it in items
                         if getattr(it, "kind", "") == "measured" and getattr(it, "confirmed", False)}))
