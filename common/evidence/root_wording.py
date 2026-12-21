"""确证根因的标题、应用视角与机理怎样留进写作素材(v1.7.3 rc10,corrections.Material.root 用)。

**为什么要有。** 原来确证根因的这几栏只认逐字见于所引实测(或候选标题)的原文:模型据实测归纳的一句话,数字和
对象都对得上,只因不是原句就整栏清空、列进「未作为写作依据」(素材让写作者别照写);标题清空后素材拿一整条实测
摘要顶替,机理一句不剩。

**怎么核。** 逐字原文照旧保留。不是原文的:
- 标题、应用视角整句核对(grounded):句中数字与对象名都出自所引实测(与潜在根因标题同一口径 Material.hypothesis)、
  锁相关说法有实测支持(supports_lock_claim)、没有说反(flipped);过了保留,不过照旧清空。
- 机理(db_mechanism / impact / mechanism)按「。；」分句,逐句同样核对,留下过关的分句,没过的逐句记改写
  (仍列进「未作为写作依据」);一句都没过的照旧整栏清空、记一条。前一句没留下时,以承接词或指代开头的后一句
  一并不留,免得指代落空。
- 正反核对(flipped),三种算说反了:所引实测里只以否定出现的说法(否定词后的两个汉字或一个英文词),句中写成肯定;
  句中否定的说法,实测里只有肯定;「由 A 升至 B」A 不小于 B(降则相反),或 A 那条单次读数的时段反而在 B 之后。
  只看讲到本句对象的那几条实测(没写对象的也算);读数开头的取数说明(「此刻（现做的估算，未执行）」)和
  「（依据：…）」「（建议：…）」这类讲通则的括注不算实测的正反。

潜在根因不走这里(relaxed=False,照旧逐字)。数字派生(四舍五入、比值、差值)不放宽;问题原文、未引用条目里的
数照旧不算来源。只读台账与提交,不改判断。
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import List, Optional, Sequence, Tuple

from ..kb.text import normalize
from . import grounding, per_run, period_match

REASON = "所引来源未证实该表述"          # 与 corrections.Material.fact 同一说法
_NEGATION = r"(?:不是|并非|没有|无法|不能|不会|未|没|不|无|非)"
_PREDICATE = re.compile(_NEGATION + r"\s*([\u4e00-\u9fff]{2}|[a-z][a-z_]{2,})")
_NOT_NEGATION = ("不同", "不断", "不少", "不过", "不仅", "不论", "无论", "非常", "无关", "不久")   # 带否定字的常用词
_NEGATED_BEFORE = re.compile(_NEGATION + r"[\u4e00-\u9fff]{0,3}\s*$")
_LEAD_NOTE = re.compile(r"^[^，,（]{0,12}（[^（）]*）")          # 读数开头「此刻（…）」这类取数说明
_ASIDE = re.compile(r"（(?:依据|建议|说明|例如|比如)[:：]")      # 讲通则的括注
_NUM = r"(\d+(?:,\d{3})*(?:\.\d+)?)"
_MOVE = re.compile(r"(?:由|从)\s*约?\s*" + _NUM + r"[^,，。;；\d]{0,12}?(升|涨|增|提高|上升|放大|拉长|降|减|下降|回落|缩短|缩小)"
                   r"(?:至|到)\s*约?\s*" + _NUM)
_FALLS = ("降", "减", "下降", "回落", "缩短", "缩小")
_CLAUSE = re.compile(r"[^。;；]+[。;；]?")
_LEAD = re.compile(r"^\s*(?:因此|所以|于是|从而|进而|则|但|而|并且|同时|这|此|该|其|它)")


def _plain(text: str) -> str:
    """去掉讲通则的括注(按括号配对,括注里再套括号也一并去掉),再归一。"""
    while (m := _ASIDE.search(text)):
        depth, end = 0, len(text)
        for i in range(m.start(), len(text)):
            depth += {"（": 1, "）": -1}.get(text[i], 0)
            if depth == 0:
                end = i + 1
                break
        text = text[:m.start()] + " " + text[end:]
    return normalize(text)


def _measured(text: str, rows: Sequence) -> str:
    """所引实测里讲到本句对象的那几条(没写对象的也算)的正文与取值。"""
    said = normalize(text)
    picked = [r for r in rows if not r.objects or any(normalize(str(o)) in said for o in r.objects)]
    return " ".join(_plain(_LEAD_NOTE.sub("", grounding.recorded_summary(r), count=1) + " "
                           + ("" if r.value is None else str(r.value))) for r in picked)


def _asserted(word: str, text: str) -> bool:
    """word 在 text 里有没有不带否定的一处。"""
    return any(not _NEGATED_BEFORE.search(text[max(0, m.start() - 6):m.start()])
               for m in re.finditer(r"(?<![a-z_])" + re.escape(word) + r"(?![a-z_])", text))


def _negated(text: str) -> dict:
    """{否定过的说法: 是否只以否定出现}。"""
    words = {m.group(1) for m in _PREDICATE.finditer(text) if m.group()[:2] not in _NOT_NEGATION}
    return {word: not _asserted(word, text) for word in words}


def _number(text: str) -> Decimal:
    return Decimal(text.replace(",", ""))


def _when(text: str, rows: Sequence) -> Optional[Tuple]:
    """数值对上的那条单次读数的时段;对不上、对上不止一条或没写起止时为 None。"""
    value = _number(text)
    half = Decimal(5).scaleb(value.as_tuple().exponent - 1)
    spans = [period_match.span(r) for r in rows
             if per_run.number(r) is not None and abs(Decimal(str(per_run.number(r))) - value) <= half]
    return spans[0] if len(spans) == 1 and spans[0] else None


def _moves_back(text: str, rows: Sequence) -> str:
    for m in _MOVE.finditer(text):
        try:
            early, late = _number(m.group(1)), _number(m.group(3))
        except InvalidOperation:
            continue
        if (late <= early) if m.group(2) not in _FALLS else (late >= early):
            return m.group()
        first, second = _when(m.group(1), rows), _when(m.group(3), rows)
        if first and second and first[0] > second[0]:
            return m.group()
    return ""


def flipped(text: str, rows: Sequence) -> str:
    """句子与所引实测说反了的那一处;没说反时为空串。"""
    said, facts = normalize(text), _measured(text, rows)
    in_facts = _negated(facts)
    for word, only_negated in in_facts.items():
        if only_negated and _asserted(word, said):
            return word
    for word in _negated(said):
        if word not in in_facts and _asserted(word, facts):
            return word
    return _moves_back(said, rows)


def grounded(material, text: str, rows: Sequence) -> bool:
    """不是原文时的核对:数字与对象出自所引实测、锁说法有支持、没说反。"""
    return (bool(text.strip(" 。；;")) and grounding.supports_lock_claim(text, rows)
            and material.hypothesis(text, rows) and not flipped(text, rows))


def whole(material, field: str, value: str, rows: Sequence, context=(), *, relaxed: bool = True) -> str:
    """标题、应用视角:整句过 grounded 的保留;否则照旧逐字核对(不过则清空并记改写)。"""
    if relaxed and value and grounded(material, value, rows):
        return value
    return material.fact(field, value, rows, context)


def clauses(material, field: str, value: str, rows: Sequence, context=(), *, relaxed: bool = True) -> str:
    """机理:整段是原文或整段过 grounded 的原样保留;否则逐句核对,留下过关的,没过的逐句记改写。"""
    from .corrections import _verbatim          # corrections 引用本模块,延后导入
    if not relaxed:
        return material.fact(field, value, rows, context)
    if not value or _verbatim(value, rows, context) or grounded(material, value, rows):
        return value
    kept: List[str] = []
    dropped: List[str] = []
    last_dropped = False
    for clause in (c.group() for c in _CLAUSE.finditer(value)):
        if not clause.strip(" 。；;"):
            continue
        ok = _verbatim(clause, rows, context) or grounded(material, clause, rows)
        ok = ok and not (last_dropped and _LEAD.search(clause))     # 前一句没留下,承接它的这句也不留
        (kept if ok else dropped).append(clause if ok else clause.strip())
        last_dropped = not ok
    if not kept:
        return material.fact(field, value, rows, context)
    for clause in dropped:
        material.change(field, clause, "", REASON, rows)
    return "".join(kept).strip()
