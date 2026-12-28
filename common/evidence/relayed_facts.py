"""本轮其他技能核实的事实转述进写作素材，以及人工执行那句的写作要求。

**为什么要有入口。** 终答由单独的写作请求只看素材写成，看不到对话里其他技能的输出。台账外的技能查到的
关键对象(会话 pid、语句号、表名、数值)不进素材，终答就一个都写不出来。判断里的 facts 是这类事实进素材的入口：
每条写「技能或命令：核实的事实」，原样列进素材，写作者引用时保留其中的会话 pid、语句号、表名和数值。

**只作事实转述。** facts 不进证据门，不能当根因依据，所以只收观察到的数值和对象：
带建议或因果断言的分句去掉(处置走 actions，因果走已确证根因)，含系统 SQL 的整条不收，没有数字或对象名的空话不收，
最多 MAX_FACTS 条、每条不超过 MAX_FACT_CHARS 字。去掉的原文记成修正，列在素材的禁写区。

**超长的拆开，不截断(1.7.2 rc7)。** 原先超长的截到分句、后半句记成修正 —— 修正都进禁写区，后半句里的读数反倒成了
「不要写」。现在在分句边界把超长事实拆成几条(先按句号、分号拆，一句仍超长再按逗号拆)，每条不超过 MAX_FACT_CHARS 字、
分别核对；带出处(「技能：」开头)的，后几条写成「技能（续）：」。一条事实最多拆成 MAX_PARTS 条、拆出的几条合起来
只算一条(不挤掉别的事实)；超过 MAX_PARTS 条的部分才记成修正。
"""
from __future__ import annotations

import re
from typing import Any, List, Mapping, Sequence, Tuple

# 标题和规则不写「证据门」这类内部流程词(v1.7.2 rc7:曾被原样抄成正文里的「未经证据门核对」);
# 也不写「没有逐条核对」(v1.7.8:被抄进正文;不能单凭转述下结论由 FACTS_RULE 交代)
HEADING = "### 本轮其他技能查到的关键事实（提交者转述）"
FACTS_RULE = ("- 其他技能查到的事实：写进正文时原样保留其中的会话 pid、语句号、表名和数值，并交代出自哪项检查"
              "；不能单凭它们下根因结论。")
# (v1.7.3 rc8)「实施方式=」写成「由 DBA 经审批后人工执行」这类整句(action_writing.manual_line),这里要求照抄整句
MANUAL_RULE = "- 处置写着「实施方式=……人工执行」的，正文里把等号后面那句原样写出，不改成别的说法，也不省略。"
MAX_FACTS = 5
MAX_FACT_CHARS = 240
MAX_PARTS = 3                   # 一条超长事实最多拆成几条
MAX_LABEL_CHARS = 40            # 「技能或命令：」出处的长度上限(更长的不当出处,后几条不加前缀)

CLAUSE_REASON = "转述事实只写观察到的数值和对象，建议和因果判断不采用"
VAGUE_REASON = "转述事实没有数字或对象名，不采用"
SQL_REASON = "转述事实里有系统 SQL，不采用"
DUPLICATE_REASON = "重复的转述事实"
CAP_REASON = "转述事实最多 %d 条" % MAX_FACTS
LONG_REASON = "转述事实超过 %d 字，其余部分没有列入" % (MAX_FACT_CHARS * MAX_PARTS)
CONTINUED = "%s（续）："

_SOURCE_KEYS = ("skill", "source", "command")
_TEXT_KEYS = ("fact", "text", "summary")
_CONCRETE = re.compile(r"\d|[A-Za-z_][\w$.-]{2,}")
_OPINION = re.compile(r"建议|应当|应该|最好|尽快|立即|马上|请(?!求)|根因|原因|导致|引起|造成|致使|源于|归因|所以|因此"
                      r"|\b(?:kill|terminate|cancel)\b|结束会话|终止|重启|重建"
                      r"|\b(?:ALTER|DROP|TRUNCATE|VACUUM|REINDEX)\s", re.I)
_CLAUSE_END = re.compile(r"(?<=[，,；;。])")
_SENTENCE_END = re.compile(r"(?<=[；;。])")
# 出处标签止于第一个不是时刻分隔的冒号:「10:05」这类数字之间的冒号属于时刻,不当标签的结尾(rc7 审查:曾把
# 「技能 gaussdb-health 在 2026-12-17 10:05 …」截成「…在 2026-12-17 10」当出处)
_LABEL = re.compile(r"^((?:[^：:]|(?<=\d)[：:](?=\d)){1,%d}?)(?:(?<!\d)[：:]|[：:](?!\d))" % MAX_LABEL_CHARS)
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


def _units(text: str, limit: int) -> List[str]:
    """按句号、分号切成句;一句仍超过 limit 再按逗号切;一个分句还超长时按字数切(不丢字)。"""
    out: List[str] = []
    for sentence in _SENTENCE_END.split(text):
        if len(sentence) <= limit:
            out.append(sentence)
            continue
        for clause in _CLAUSE_END.split(sentence):
            out.extend(clause[i:i + limit] for i in range(0, len(clause), limit))
    return [u for u in out if u]


def _pack(units: Sequence[str], limit: int) -> List[str]:
    """相邻的句子并成一条,每条不超过 limit。"""
    parts: List[str] = []
    current = ""
    for unit in units:
        if current and len(current + unit) > limit:
            parts.append(current)
            current = ""
        current += unit
    return parts + ([current] if current else [])


def split(text: str) -> Tuple[Tuple[str, ...], str]:
    """超长事实 → (拆出的几条, 超出 MAX_PARTS 条没列入的部分);不超长的原样一条、没有余下部分。
    带出处(「技能或命令：」开头)的,后几条加「出处（续）：」;每条都不超过 MAX_FACT_CHARS 字。"""
    if len(text) <= MAX_FACT_CHARS:
        return (text,), ""
    label = _LABEL.match(text)
    prefix = CONTINUED % label.group(1).strip() if label and label.group(1).strip() else ""
    limit = MAX_FACT_CHARS - len(prefix)
    pieces = [p.strip().rstrip(_TRAILING) for p in _pack(_units(text, limit), limit)]
    pieces = [p for p in pieces if p]
    if not pieces:                       # 全是标点、拆不出内容:交给调用方当空话处理
        return (), ""
    kept = tuple([pieces[0]] + [prefix + p for p in pieces[1:MAX_PARTS]])
    return kept, "；".join(pieces[MAX_PARTS:])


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
    return kept


def _adopted(field: str, text: str, kept: Sequence[str], notes: List[Note]) -> List[str]:
    """一条事实拆开后逐条核对(系统 SQL、建议与因果、空话、重复),返回采用的几条。"""
    pieces, rest = split(text)
    if not pieces:
        notes.append((field, text, VAGUE_REASON))
        return []
    if rest:
        notes.append((field, rest, LONG_REASON))
    fresh: List[str] = []
    for fact in (_clean(field, piece, notes) for piece in pieces):
        if not fact:
            continue
        if fact in kept or fact in fresh:
            notes.append((field, fact, DUPLICATE_REASON))
        else:
            fresh.append(fact)
    return fresh


def normalize(facts: Sequence[str]) -> Tuple[Tuple[str, ...], Tuple[Note, ...]]:
    """返回(采用的事实, 未采用部分的修正记录)。一条超长事实拆出的几条合起来只算一条(MAX_FACTS 按提交的条数算)。"""
    kept: List[str] = []
    notes: List[Note] = []
    count = 0
    for i, text in enumerate(facts):
        field = "facts[%d]" % i
        fresh = _adopted(field, text, kept, notes)
        if not fresh:
            continue
        if count >= MAX_FACTS:
            notes.extend((field, fact, CAP_REASON) for fact in fresh)
            continue
        kept.extend(fresh)
        count += 1
    return tuple(kept), tuple(notes)


def brief_lines(facts: Sequence[str]) -> List[str]:
    return ["", HEADING, *("- " + fact for fact in facts)] if facts else []


def rules(judgment: Any) -> List[str]:
    """写作要求里追加的两条:转述事实原样保留标识;人工执行的处置原样写出「实施方式=」那句。"""
    out = [FACTS_RULE] if getattr(judgment, "facts", ()) else []
    if any(getattr(action, "manual", False) for action in getattr(judgment, "actions", ())):
        out.append(MANUAL_RULE)
    return out
