"""七个信息槽(设计 §3.2):对象、时间、现象、范围、变化、因果证据、排除。

一个槽有三种状态:空(empty)、只有触发方的说法(claimed,待核实)、有本次实测(measured)。
触发方给的告警、线索一律先记成 claimed;库内白名单脚本或管控接口取到的数才算 measured。
槽板是不可变的:每次吸收新事实都返回新槽板,编排各轮之间靠 state.json 传递。
"""
from __future__ import annotations

import dataclasses
import re
from typing import Any, Dict, Iterable, Mapping, Sequence, Tuple

from .facts import (SLOT_CAUSE, SLOT_CHANGE, SLOT_EXCLUSION, SLOT_LABELS, SLOT_OBJECT, SLOT_PHENOMENON, SLOT_SCOPE,
                    SLOT_TIME, SLOTS, Fact)
from .trigger import Trigger

EMPTY, CLAIMED, MEASURED = "empty", "claimed", "measured"
_RANK = {EMPTY: 0, CLAIMED: 1, MEASURED: 2}
MAX_BASIS = 4
INSPECT_CATEGORY = "inspect"          # 编排层记进台账的库外 / 分析事实统一用这个 category,metric 存槽名

_CHANGE_TEXT = re.compile(r"变更|改了|修改|参数|发布|上线|升级|切换|DDL", re.I)
_OBJECT_SRC = re.compile(r"^(?:env\.|triage\.env|health\.replication|health\.sync)|replication|standby|role", re.I)
_CHANGE_SRC = re.compile(r"change|config|guc|param|ddl", re.I)
_TIME_SRC = re.compile(r"series|asp|wdr|time_model|timeline|window|onset|history", re.I)
_INSTANCE_OBJECTS = ("实例", "instance", "")
_CLAIM_PREFIX = re.compile(r"^触发方(?:给的实例|给的时间|的说法|的线索|提到变更)：")


@dataclasses.dataclass(frozen=True)
class SlotEntry:
    slot: str
    state: str = EMPTY
    basis: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {"slot": self.slot, "label": SLOT_LABELS[self.slot], "state": self.state, "basis": list(self.basis)}


@dataclasses.dataclass(frozen=True)
class SlotBoard:
    entries: Tuple[SlotEntry, ...] = tuple(SlotEntry(s) for s in SLOTS)

    def get(self, slot: str) -> SlotEntry:
        return next(e for e in self.entries if e.slot == slot)

    def states(self) -> Dict[str, str]:
        return {e.slot: e.state for e in self.entries}

    def missing(self) -> Tuple[str, ...]:
        """没有本次实测的槽(空的和只有触发方说法的)。"""
        return tuple(e.slot for e in self.entries if e.state != MEASURED)

    def claimed(self) -> Tuple[str, ...]:
        return tuple(e.slot for e in self.entries if e.state == CLAIMED)

    def mark(self, slot: str, state: str, basis: str) -> "SlotBoard":
        """返回新槽板:状态只升不降,依据去重后最多留 MAX_BASIS 条。"""
        if slot not in SLOTS:
            raise ValueError("未知的信息槽 %r" % slot)
        out = []
        for e in self.entries:
            if e.slot != slot:
                out.append(e)
                continue
            new_state = state if _RANK[state] > _RANK[e.state] else e.state
            kept = tuple(dict.fromkeys(e.basis + ((basis,) if basis else ())))[:MAX_BASIS]
            out.append(dataclasses.replace(e, state=new_state, basis=kept))
        return SlotBoard(tuple(out))

    def to_dict(self) -> Dict[str, Any]:
        return {e.slot: e.to_dict() for e in self.entries}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SlotBoard":
        entries = []
        for slot in SLOTS:
            raw = data.get(slot) if isinstance(data, Mapping) else None
            raw = raw if isinstance(raw, Mapping) else {}
            state = str(raw.get("state") or EMPTY)
            entries.append(SlotEntry(slot, state if state in _RANK else EMPTY,
                                     tuple(str(b) for b in raw.get("basis") or () if str(b).strip())[:MAX_BASIS]))
        return cls(tuple(entries))


def from_trigger(trigger: Trigger) -> SlotBoard:
    """第 0 轮:按触发报文填槽。实例本身只是「要查谁」,主备、版本要登录后实测,对象槽此时仍算待核实。"""
    board = SlotBoard().mark(SLOT_OBJECT, CLAIMED, "触发方给的实例：%s" % trigger.instance)
    if trigger.window or trigger.alert.get("starts_at"):
        span = "%s ~ %s" % (trigger.window.get("from", ""), trigger.window.get("to", ""))
        when = trigger.alert.get("starts_at") or span
        board = board.mark(SLOT_TIME, CLAIMED, "触发方给的时间：%s" % when)
    if trigger.alert or trigger.text:
        what = trigger.alert.get("name") or trigger.alert.get("metric") or trigger.text[:60]
        board = board.mark(SLOT_PHENOMENON, CLAIMED, "触发方的说法：%s" % what)
    if trigger.hints:
        board = board.mark(SLOT_SCOPE, CLAIMED, "触发方的线索：%s" % "，".join(
            "%s=%s" % kv for kv in trigger.hints.items()))
    if _CHANGE_TEXT.search(trigger.text or ""):
        board = board.mark(SLOT_CHANGE, CLAIMED, "触发方提到变更：%s" % trigger.text[:60])
    return board


def claim_text(basis: str) -> str:
    """槽依据里的触发方说法 → 只留说法本身(「触发方的说法：CPU 使用率高」→「CPU 使用率高」),回执与待人工确认里不重复前缀。"""
    return _CLAIM_PREFIX.sub("", str(basis or ""), count=1)


def absorb_facts(board: SlotBoard, facts: Iterable[Fact]) -> SlotBoard:
    for fact in facts:
        board = board.mark(fact.slot, CLAIMED if fact.claimed else MEASURED, "%s：%s" % (fact.source, fact.summary[:80]))
    return board


def absorb_login(board: SlotBoard, role: str, version: str) -> SlotBoard:
    """登录取到的主备角色与版本是对象槽的实测。"""
    bits = [b for b in (role, version) if b and not b.startswith("未")]
    return board.mark(SLOT_OBJECT, MEASURED, "登录实测：" + "，".join(bits)) if bits else board


def slots_of_item(item: Any) -> Tuple[str, ...]:
    """台账条目落在哪几个槽(按来源、类别与对象的启发式判断;编排层记的事实按 metric 里的槽名)。"""
    if getattr(item, "kind", "") != "measured" or not getattr(item, "confirmed", False):
        return ()
    if getattr(item, "category", "") == INSPECT_CATEGORY and getattr(item, "metric", "") in SLOTS:
        return (item.metric,)
    src = "%s %s" % (getattr(item, "source", ""), getattr(item, "category", ""))
    out = [SLOT_PHENOMENON]
    if _OBJECT_SRC.search(src):
        out.append(SLOT_OBJECT)
    if _CHANGE_SRC.search(src):
        out.append(SLOT_CHANGE)
    if _TIME_SRC.search(src):
        out.append(SLOT_TIME)
    objects = [str(o).strip() for o in getattr(item, "objects", ()) or ()]
    if any(o not in _INSTANCE_OBJECTS for o in objects):
        out.append(SLOT_SCOPE)
    return tuple(out)


def absorb_items(board: SlotBoard, items: Sequence[Any]) -> SlotBoard:
    for item in items:
        for slot in slots_of_item(item):
            board = board.mark(slot, MEASURED, "%s：%s" % (item.id, str(item.summary)[:80]))
    return board


def label_line(board: SlotBoard) -> str:
    """回执里的一行:①对象✔ ②时间✘ …(✔ 实测、△ 只有触发方说法、✘ 空)。"""
    mark = {MEASURED: "✔", CLAIMED: "△", EMPTY: "✘"}
    return " ".join("%s%s" % (SLOT_LABELS[e.slot], mark[e.state]) for e in board.entries)


__all__ = ["CLAIMED", "EMPTY", "INSPECT_CATEGORY", "MEASURED", "SLOT_CAUSE", "SLOT_EXCLUSION", "SlotBoard", "SlotEntry",
           "absorb_facts", "absorb_items", "absorb_login", "from_trigger", "label_line", "slots_of_item"]
