"""先例豁免时找回模型自己写下的排除理由(v1.7.8)。

**为什么要有。** 先例说明(kb_adoption.precedent_note / not_adopted_reason)整段逐字核对,里面有一个数字对不上就整段
摘掉(corrections.Material.fact),先例随之没了说明,收口时记成「关系尚未核清」(submission.waive_pending_precedents),
写作素材要求写「与先例……的异同尚未核实」。可模型其实已经按实测排除了这条先例,正文被要求写成没核实,读起来是误写。

**怎么做。** 从修正记录里找回被摘掉的那段原文,按先例编号切成段:点到了这条先例(编号、编号前两节或题名)、带着排除
结论的,按括号外的分句只去掉数字对不上的分句(数字核对与证据门同一个函数),排除结论留下;去完没有排除结论了就不用,
照旧写「异同尚未核实」。整段没点任何先例编号、而待核的先例只有一条时,这段就算说的是它。
"""
from __future__ import annotations

import re
from typing import Dict, Iterable, List, Mapping, Sequence

from .grounding import _KB_CODE
from .grounding_claims import ungrounded_number

NOTE_FIELDS = ("kb_adoption.precedent_note", "kb_adoption.not_adopted_reason")
# 排除结论的说法:模型写「不适用」「不符」「与先例不同」「可以排除」这类
EXCLUDED = re.compile(r"不适用|不符|不同|不一致|不吻合|对不上|排除|不采用|未采用|无关|不是同一|不属于")
_OPEN, _CLOSE = "（(「“《[", "）)」”》]"
_SENTENCE_ENDS, _CLAUSE_ENDS = "。；;\n", "，,：:。；;\n"
REASON_CHARS = 200


def _split(text: str, ends: str) -> List[str]:
    """按括号外的 ends 切开,每段带着自己的标点。"""
    out, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        if ch in _OPEN:
            depth += 1
        elif ch in _CLOSE:
            depth = max(0, depth - 1)
        elif ch in ends and depth == 0:
            out.append(text[start:i + 1])
            start = i + 1
    return [p for p in out + [text[start:]] if p.strip()]


def removed_notes(corrections: Iterable) -> List[str]:
    """修正记录里被整段摘掉的先例说明原文(按记录先后,去重)。"""
    notes = [c.original for c in corrections
             if getattr(c, "field", "") in NOTE_FIELDS and not getattr(c, "replacement", "") and getattr(c, "original", "")]
    return list(dict.fromkeys(n for n in notes if n.strip()))


def _names(pid: str, title: str) -> List[str]:
    """认这条先例的说法:完整编号、编号前两节(S3-20240102)、题名。"""
    short = "-".join(pid.split("-")[:2])
    return [n for n in dict.fromkeys((pid, short, title)) if n and len(n) >= 4]


def _blocks(note: str, names: Sequence[str], alone: bool) -> List[str]:
    """note 里说这条先例的那几段:从点到它的句子起,到点到别的先例编号的句子前。alone:整段没点编号也算它。"""
    sentences = _split(note, _SENTENCE_ENDS)
    if alone and not any(_KB_CODE.search(s) for s in sentences):
        return ["".join(sentences)]
    blocks, current = [], None
    for sentence in sentences:
        mine = any(n in sentence for n in names)
        if mine:
            current = [sentence] if current is None else current + [sentence]
        elif _KB_CODE.search(sentence):
            if current:
                blocks.append("".join(current))
            current = None
        elif current is not None:
            current.append(sentence)
    if current:
        blocks.append("".join(current))
    return blocks


def _grounded(block: str, rows: Sequence, context: str) -> str:
    """只去掉数字对不上的分句,其余照原文;收尾标点统一成句号。"""
    kept = [c for c in _split(block, _CLAUSE_ENDS) if not ungrounded_number(c, rows, context)]
    text = "".join(kept).strip().rstrip("，,：:；;。")
    text = re.sub(r"[，,：:；;]{2,}", lambda m: m.group()[-1], text)
    return text + "。" if text else ""


def excluded_reasons(pids: Sequence[str], titles: Mapping[str, str], corrections: Iterable, rows: Sequence,
                     context: str = "") -> Dict[str, str]:
    """待核的先例里,模型在被摘掉的说明里已写明排除的:{编号: 去掉对不上的数字后的排除理由}。没有的不在结果里。"""
    notes = removed_notes(corrections)
    found: Dict[str, str] = {}
    for pid in pids:
        names = _names(pid, titles.get(pid, ""))
        for note in notes:
            parts = [_grounded(b, rows, context) for b in _blocks(note, names, len(pids) == 1)]
            reason = _clip("".join(p for p in parts if EXCLUDED.search(p)))
            if reason:
                found[pid] = reason
                break
    return found


def _clip(reason: str) -> str:
    """超过 REASON_CHARS 的按分句截短;截完不再带排除结论的不用。"""
    if len(reason) <= REASON_CHARS:
        return reason
    kept = ""
    for clause in _split(reason, _CLAUSE_ENDS):
        if len(kept) + len(clause) > REASON_CHARS:
            break
        kept += clause
    kept = kept.strip().rstrip("，,：:；;。")
    return kept + "。" if kept and EXCLUDED.search(kept) else ""
