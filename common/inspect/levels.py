"""首轮上下文分级 L0–L3(设计 §3.1)。

四档走同一条流水线,区别只在哪些信息槽一开始是空的;级别只决定现象画像怎么开(L0/L1 全开采集)
和回执、正文里要不要写「本次依据」。source / ref / db / deadline_s 是审计与路由信息,不算上下文。
"""
from __future__ import annotations

import dataclasses
import re

from .trigger import Trigger

L0, L1, L2, L3 = "L0", "L1", "L2", "L3"
LEVELS = (L0, L1, L2, L3)
LABELS = {
    L0: "只给了实例",
    L1: "实例 + 时间窗或一句泛泛的描述",
    L2: "实例 + 告警",
    L3: "实例 + 告警或描述 + 具体线索",
}

# 一句话里的「具体线索」:schema.表、pid、语句号。IP 已在解析时从正文里拿掉,不会误认成 schema.表
_CLUE_RE = re.compile(
    r"(?<![\w.])[A-Za-z_][\w$]*\.[A-Za-z_][\w$]*(?![\w.])"
    r"|\bpid\s*[=:：]?\s*\d+|\bsql_?id\s*[=:：]?\s*-?\d+|\bunique_sql_id\b",
    re.I,
)


@dataclasses.dataclass(frozen=True)
class Level:
    code: str
    reason: str

    @property
    def sparse(self) -> bool:
        """上下文不足(L0/L1):现象画像全开采集,正文写「本次依据」。"""
        return self.code in (L0, L1)


def has_clue(trigger: Trigger) -> bool:
    return bool(trigger.hints) or bool(_CLUE_RE.search(trigger.text or ""))


def classify(trigger: Trigger) -> Level:
    if has_clue(trigger) and (trigger.alert or trigger.text or trigger.hints):
        return Level(L3, LABELS[L3])
    if trigger.alert:
        return Level(L2, LABELS[L2])
    if trigger.window or trigger.text:
        return Level(L1, LABELS[L1])
    return Level(L0, LABELS[L0])
