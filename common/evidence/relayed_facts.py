"""本轮其他技能核实的事实转述进写作素材，以及「需人工执行」的写作要求。

**为什么要有入口。** 终答由单独的写作请求只看素材写成，看不到对话里其他技能的输出。台账外的技能查到的
关键对象(会话 pid、语句号、表名、数值)不进素材，终答就一个都写不出来。判断里的 facts 是这类事实进素材的入口：
每条写「技能或命令：核实的事实」，原样列进素材，写作者引用时保留其中的会话 pid、语句号、表名和数值。

**只作事实转述。** facts 不进证据门，不能当根因依据，所以只收观察到的数值和对象：
带建议或因果断言的分句去掉(处置走 actions，因果走已确证根因)，含系统 SQL 的整条不收，没有数字或对象名的空话不收，
最多 MAX_FACTS 条、每条不超过 MAX_FACT_CHARS 字(超长的截到分句)。去掉的原文记成修正，列在素材的禁写区。
"""
from __future__ import annotations

import re
from typing import Any, List, Mapping, Sequence, Tuple

HEADING = "### 本轮其他技能核实的关键事实（提交者转述，未经证据门核对）"
FACTS_RULE = ("- 其他技能核实的事实：写进正文时原样保留其中的会话 pid、语句号、表名和数值，并交代出自哪项检查；"
              "它们未经证据门核对，不能单凭它们下根因结论。")
MANUAL_RULE = "- 处置写着「实施方式=需人工执行」的，正文里原样写出「需人工执行」，不改成别的说法，也不省略。"
MAX_FACTS = 5
MAX_FACT_CHARS = 240

CLAUSE_REASON = "转述事实只写观察到的数值和对象，建议和因果判断不采用"
VAGUE_REASON = "转述事实没有数字或对象名，不采用"
SQL_REASON = "转述事实里有系统 SQL，不采用"
DUPLICATE_REASON = "重复的转述事实"
CAP_REASON = "转述事实最多 %d 条" % MAX_FACTS
LONG_REASON = "转述事实超过 %d 字，截到分句" % MAX_FACT_CHARS

_SOURCE_KEYS = ("skill", "source", "command")
_TEXT_KEYS = ("fact", "text", "summary")
_CONCRETE = re.compile(r"\d|[A-Za-z_][\w$.-]{2,}")
_OPINION = re.compile(r"建议|应当|应该|最好|尽快|立即|马上|请(?!求)|根因|原因|导致|引起|造成|致使|源于|归因|所以|因此"
                      r"|\b(?:kill|terminate|cancel)\b|结束会话|终止|重启|重建"
                      r"|\b(?:ALTER|DROP|TRUNCATE|VACUUM|REINDEX)\s", re.I)
_CLAUSE_END = re.compile(r"(?<=[，,；;。])")
_TRAILING = "，,；;。 "

Note = Tuple[str, str, str]                     # (字段, 未采用的原文, 理由)


def _entry_text(value: Any) -> str:
    if isinstance(value, Mapping):
        source = next((str(value[k]).strip() for k in _SOURCE_KEYS if str(value.get(k) or "").strip()), "")
        text = next((str(value[k]).strip() for k in _TEXT_KEYS if str(value.get(k) or "").strip()), "")
        return "%s：%s" % (source, text) if source and text else text
    return str(value or "").strip()


def parse(raw: Any) -> Tuple[str, ...]:
    """判断 JSON 里的 facts:字符串、字符串列表或 {skill, fact} 列表,统一成一行一条的字符串。"""
    values = [raw] if isinstance(raw, (str, Mapping)) else raw if isinstance(raw, (list, tuple)) else ()
    texts = (" ".join(_entry_text(v).split()) for v in values)
    return tuple(t for t in texts if t)


def _cut(text: str) -> str:
    out = ""
    for clause in _CLAUSE_END.split(text):
        if len(out + clause) > MAX_FACT_CHARS:
            break
        out += clause
    return out.rstrip(_TRAILING) or text[:MAX_FACT_CHARS - 1] + "…"


def _clean(field: str, text: str, notes: List[Note]) -> str:
    from .gate import _SYS_SQL_RE

    if _SYS_SQL_RE.search(text):
        notes.append((field, text, SQL_REASON))
        return ""
    clauses = _CLAUSE_END.split(text)
    dropped = "".join(c for c in clauses if _OPINION.search(c))
    kept = "".join(c for c in clauses if not _OPINION.search(c)).rstrip(_TRAILING)
    if dropped:
        notes.append((field, dropped.strip(_TRAILING), CLAUSE_REASON))
    if kept and not _CONCRETE.search(kept):
        notes.append((field, kept, VAGUE_REASON))
        return ""
    if len(kept) > MAX_FACT_CHARS:
        cut = _cut(kept)
        notes.append((field, kept[len(cut):].strip(_TRAILING) or kept, LONG_REASON))
        kept = cut
    return kept


def normalize(facts: Sequence[str]) -> Tuple[Tuple[str, ...], Tuple[Note, ...]]:
    """返回(采用的事实, 未采用部分的修正记录)。"""
    kept: List[str] = []
    notes: List[Note] = []
    for i, text in enumerate(facts):
        field = "facts[%d]" % i
        fact = _clean(field, text, notes)
        if not fact:
            continue
        if fact in kept:
            notes.append((field, fact, DUPLICATE_REASON))
        elif len(kept) >= MAX_FACTS:
            notes.append((field, fact, CAP_REASON))
        else:
            kept.append(fact)
    return tuple(kept), tuple(notes)


def brief_lines(facts: Sequence[str]) -> List[str]:
    return ["", HEADING, *("- " + fact for fact in facts)] if facts else []


def rules(judgment: Any) -> List[str]:
    """写作要求里追加的两条:转述事实原样保留标识;需人工执行的处置原样写出这几个字。"""
    out = [FACTS_RULE] if getattr(judgment, "facts", ()) else []
    if any(getattr(action, "manual", False) for action in getattr(judgment, "actions", ())):
        out.append(MANUAL_RULE)
    return out
