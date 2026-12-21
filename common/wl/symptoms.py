"""按现象检索:「要什么」里只有现象(报错原文、症状描述)时,用 DBA 术语表与列字典找相关的系统视图。

词根:中文术语按术语表(terms.TERMS)翻成英文词根;英文词按 EN_TERMS 翻,没列出的去掉词尾后当词根。
视图名、列名按下划线拆词并去掉复数等词尾;词根与词相同算命中,5 个字母以上的词根也可以是词的开头(confl → conflict)。
视图打分:每个词根命中视图名的词记 3 分、只命中某个列名记 1 分,再乘词根的区分度(命中的视图越少越高);
同一族的视图(按同义归一)只留得分最高的一个。只读列字典,不访问数据库。
角色词(v1.7.2 rc7,context_roles):主库、备库这类词只交代在哪一台上;句子里没有复制语义的词(terms.REPLICATION_CUES,
备库另认 STANDBY_CUES)时只作上下文、不产生词根,免得「主库 CPU 打满」被 sender 拉到复制类视图。
「延迟」(lag_context):和复制、主备、备库、回放这类词(terms.LAG_CUES)同句才是复制延迟;单独出现按耗时配
(terms.LATENCY_ROOTS),「主库查询延迟高」不去复制类视图。
"""
from __future__ import annotations

import dataclasses
import functools
import math
import re
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from . import syscols
from .terms import (EN_PHRASES, EN_TERMS, LAG_CUES, LAG_TERM, LATENCY_ROOTS, REPLICATION_CUES, ROLE_TERMS,
                    STANDBY_CUES, STANDBY_ROLES, STOP, TERMS)

NAME_HIT, COLUMN_HIT, SECOND = 3.0, 1.0, 0.3
COLUMN_EXACT = 2.0           # 带下划线的词根(dead_tup、temp_files 这类)就是具体的列,命中列名记这么多
SUBSTRING_MIN = 8            # 这么长的词根也认词中间(frozenxid → datfrozenxid)
MIN_TOP_SCORE = 3.0          # 第一名低于这个分(只碰上了很泛的词)就当没找到
KEEP_RATIO = 0.35            # 只列得分不低于第一名这个比例的
SHOW_TOP, MATCH_TOP = 5, 3   # 输出里列几个;拿前几个去配白名单条目
DRAFT_COLUMNS = 12           # 申请草稿最多写几列
_EN_WORD = re.compile(r"[a-z][a-z0-9_]{2,}")
_NAME_STOP = frozenset({"pg", "gs", "dbe", "perf", "get", "global", "information", "schema"})
PREFIX_MIN = 5               # 词根至少这么长才按「词的开头」比(temp 不去配 template)


@dataclasses.dataclass(frozen=True)
class RelatedView:
    view: str
    score: float
    roots: Tuple[str, ...]

    def to_dict(self) -> Dict[str, object]:
        return {"view": self.view, "score": round(self.score, 2), "roots": list(self.roots)}


def _stem(word: str) -> str:
    if word.endswith("ing") and len(word) > 6:
        return word[:-3]
    if word.endswith("ies") and len(word) > 5:
        return word[:-3] + "y"
    if word.endswith("s") and not word.endswith("ss") and len(word) > 4:
        return word[:-1]
    return word


Concept = Tuple[str, ...]          # 一个术语 / 英文词给出的几个词根(打分时取其中命中最好的一个)


def _cued(text: str, compact: str, cues: Sequence[str]) -> bool:
    """句子里有这些词:中文按去掉空白后包含比,英文按整词比(可带复数 s)。"""
    for cue in cues:
        if cue.isascii():
            if re.search(r"(?<![a-z0-9_])%ss?(?![a-z0-9_])" % re.escape(cue), text):
                return True
        elif cue in compact:
            return True
    return False


def lag_context(need: str) -> bool:
    """句子里的「延迟」是复制延迟:和 terms.LAG_CUES 里的词(复制、主备、备库、回放、lag…)同句。"""
    text = (need or "").lower()
    compact = re.sub(r"\s+", "", text)
    return LAG_TERM in compact and _cued(text, compact, LAG_CUES)


def context_roles(need: str) -> FrozenSet[str]:
    """只作上下文的角色词(terms.ROLE_TERMS):句子里没有复制语义的词(复制延迟也算)时,主库、备库这类词不产生词根。"""
    text = (need or "").lower()
    compact = re.sub(r"\s+", "", text)
    if _cued(text, compact, REPLICATION_CUES) or lag_context(need):
        return frozenset()
    standby = _cued(text, compact, STANDBY_CUES)
    return frozenset(r for r in ROLE_TERMS if not (standby and r in STANDBY_ROLES))


def concepts_of(need: str) -> Tuple[Concept, ...]:
    """「要什么」里的概念:中文术语按术语表(长的先配,配上的部分不再拆短词);
    英文词按 EN_TERMS,其余去掉词尾当词根;带下划线的词再拆开各算一个。"""
    raw = (need or "").lower()
    compact, used = re.sub(r"\s+", "", raw), set()
    out: List[Concept] = []
    context = context_roles(need)               # 只作上下文的角色词:照样占位(不再拆短词),不给词根
    latency = not lag_context(need)             # 单独的「延迟」说的是耗时
    for term in sorted(TERMS, key=len, reverse=True):
        low = term.lower()
        if low.isascii():                       # IO、CPU 这类:按整词认,不认 permission 里的 io
            if re.search(r"(?<![a-z0-9_])%s(?![a-z0-9_])" % re.escape(low), raw):
                out, used = out + [TERMS[term]], used | {low}
        elif low in compact:
            roots = LATENCY_ROOTS if (term == LAG_TERM and latency) else TERMS[term]
            kept = [] if term in context else [roots]
            out, compact = out + kept, compact.replace(low, " ")
    for phrase in sorted(EN_PHRASES, key=len, reverse=True):
        if phrase in raw:
            out, raw = out + [EN_PHRASES[phrase]], raw.replace(phrase, " ")
    for word in _EN_WORD.findall(raw):
        if word in STOP or word in used:
            continue
        if word in EN_TERMS:
            out.append(EN_TERMS[word])
            continue
        parts = [word] + (word.split("_") if "_" in word else [])
        out.extend((_stem(p),) for p in parts if len(p) >= 3 and p not in STOP)
    return tuple(dict.fromkeys(out))


def roots_of(need: str) -> Tuple[str, ...]:
    return tuple(dict.fromkeys(r for c in concepts_of(need) for r in c))


def _words(name: str) -> FrozenSet[str]:
    """按下划线拆词,每个词另加去掉词尾的形式(locks → lock、waiting → wait)。"""
    parts = [t for t in name.split("_") if t]
    return frozenset(parts) | frozenset(_stem(t) for t in parts)


def _tokens(name: str) -> FrozenSet[str]:
    return frozenset(t for t in _words(name.split(".")[-1]) if t not in _NAME_STOP)


@dataclasses.dataclass(frozen=True)
class _Index:
    names: Mapping[str, FrozenSet[str]]           # 视图 → 视图名的词
    columns: Mapping[str, Tuple[str, ...]]        # 视图 → 列名
    column_words: Mapping[str, FrozenSet[str]]    # 视图 → 列名的词


@functools.lru_cache(maxsize=4)
def _index(path: str = syscols.DATA_FILE) -> _Index:
    dic = syscols.load(path)
    views = {v: cols for v, cols in dic.views.items() if v not in dic.functions}    # 审计函数不是视图,不按现象配
    names = {v: _tokens(v) for v in views}
    words = {v: frozenset(t for c in cols for t in _words(c)) for v, cols in views.items()}
    return _Index(names, views, words)


def _hit_word(words: FrozenSet[str], root: str) -> bool:
    if root in words:
        return True
    if len(root) >= SUBSTRING_MIN:
        return any(root in w for w in words)
    return len(root) >= PREFIX_MIN and any(w.startswith(root) for w in words)


def _hit(idx: _Index, view: str, root: str) -> float:
    """词根命中视图名记 NAME_HIT,只命中列名记 COLUMN_HIT;带下划线的词根按整名包含比。"""
    if "_" in root:
        if root in view.split(".")[-1]:
            return NAME_HIT
        return COLUMN_EXACT if any(root in c for c in idx.columns[view]) else 0.0
    if _hit_word(idx.names[view], root):
        return NAME_HIT
    return COLUMN_HIT if _hit_word(idx.column_words[view], root) else 0.0


def _weights(idx: _Index, roots: Sequence[str]) -> Dict[str, float]:
    """词根的区分度:命中的视图越少越高(只命中一两个视图的词根最能说明问题)。"""
    total = float(len(idx.names) + 1)
    out: Dict[str, float] = {}
    for r in roots:
        df = sum(1 for v in idx.names if _hit(idx, v, r))
        if df:
            out[r] = math.log(total / (df + 1.0)) + 0.1
    return out


_FAMILY_PREFIX = ("summary_", "global_", "pgxc_", "pg_", "gs_")


def family(view: str) -> str:
    """同一族的视图(pg_stat_x / dbe_perf.[summary_|global_]stat_x / gs_x 与 dbe_perf.x 等)归到同一个键。"""
    from .match import canon                    # 延迟导入:match 导入本模块
    base = canon(view).split(".")[-1]
    stripped = True
    while stripped:
        stripped = False
        for prefix in _FAMILY_PREFIX:
            if base.startswith(prefix):
                base, stripped = base[len(prefix):], True
    return base


def _score(idx: _Index, view: str, concepts: Sequence[Concept], weights: Mapping[str, float]
           ) -> Optional[RelatedView]:
    """每个概念:命中最好的词根记满分,其余命中的词根记 SECOND 倍(多词根的术语不因词根多而占太多便宜);
    同一个词根在一个视图上只记一次;各概念相加。"""
    total, roots = 0.0, []
    for concept in concepts:
        hits = sorted(((_hit(idx, view, r) * weights[r], r) for r in concept
                       if r in weights and r not in roots), reverse=True)
        hits = [(s, r) for s, r in hits if s > 0]
        if hits:
            total += hits[0][0] + SECOND * sum(s for s, _r in hits[1:])
            roots = roots + [r for _s, r in hits]
    return RelatedView(view, total, tuple(roots)) if roots else None


def related_views(need: str, path: str = syscols.DATA_FILE) -> Tuple[RelatedView, ...]:
    """与现象相关的系统视图,按得分从高到低;同一族只留一个;第一名太低时返回空。"""
    idx = _index(path)
    concepts = concepts_of(need)
    weights = _weights(idx, [r for c in concepts for r in c])
    scored = [v for v in (_score(idx, view, concepts, weights) for view in idx.names) if v is not None]
    best = _by_family(scored)
    if not best or best[0].score < MIN_TOP_SCORE:
        return ()
    return tuple(v for v in best if v.score >= KEEP_RATIO * best[0].score)[:SHOW_TOP]


def _concept_cover(idx: _Index, view: str, concept: Concept) -> Tuple[bool, int]:
    """视图在一个概念上:视图名有没有命中它的词根、一共命中了几个词根(视图名或列名)。"""
    hits = [_hit(idx, view, r) for r in concept]
    return any(h == NAME_HIT for h in hits), sum(1 for h in hits if h > 0)


def covers_more(view: str, top: str, need: str, path: str = syscols.DATA_FILE) -> bool:
    """view 与 top 的视图名命中同一个概念,且在这个概念上 view 命中的词根比 top 多:说的是同一件事、覆盖得更全
    (得分低只是因为命中的词根更常见、区分度低)。供「主视图」判断用(match.primary_views)。"""
    idx = _index(path)
    if view not in idx.names or top not in idx.names:
        return False
    for concept in concepts_of(need):
        view_named, view_count = _concept_cover(idx, view, concept)
        top_named, top_count = _concept_cover(idx, top, concept)
        if view_named and top_named and view_count > top_count:
            return True
    return False


def _preferred(view: str) -> Tuple[bool, bool, int, str]:
    return ("global_" in view or "summary_" in view, "." in view, len(view), view)


def _by_family(scored: Sequence[RelatedView]) -> List[RelatedView]:
    """同一族只留一个:分数取族里最高的,名字取族里最常用的(不带模式的 pg_* 优先,global_ / summary_ 靠后)。"""
    groups: Dict[str, List[RelatedView]] = {}
    for v in scored:
        groups[family(v.view)] = groups.get(family(v.view), []) + [v]
    out = []
    for members in groups.values():
        top = max(members, key=lambda m: m.score)
        name = min((m.view for m in members if m.score >= top.score * 0.8), key=_preferred)
        out.append(RelatedView(name, top.score, top.roots))
    return sorted(out, key=lambda v: (-v.score,) + _preferred(v.view))


def draft_sql(view: RelatedView, path: str = syscols.DATA_FILE) -> str:
    """按视图拟一条只读草稿:列不多就全写;多的写与现象词根相关的列,再补前几列,最多 DRAFT_COLUMNS 列。"""
    cols = _index(path).columns.get(view.view, ())
    if not cols:
        return ""
    if len(cols) > DRAFT_COLUMNS:
        related = [c for c in cols if any(_hit_word(_words(c), r) or ("_" in r and r in c) for r in view.roots)]
        pick = set(related[:DRAFT_COLUMNS // 2]) | set(cols[:DRAFT_COLUMNS - min(len(related), DRAFT_COLUMNS // 2)])
        cols = tuple(c for c in cols if c in pick)
    return "SELECT %s FROM %s" % (", ".join(cols), view.view)
