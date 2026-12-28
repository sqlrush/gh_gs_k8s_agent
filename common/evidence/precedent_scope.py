"""先例要求采用的范围(v1.7.7):台账里没有先例所属类别的读数、问题也没说到这一类时,不要求采用或反证。

**为什么。** 例如问删父表慢、子表外键列缺前导索引,知识库按分数带回
「大对象追加异常·动态内存耗尽」「定时统计任务·TOAST 冻结清理」这类高分已确认先例;台账里只有首诊背景与外键行读数,
没有内存、回收类读数,问题也没说到。证据门仍要求「采用或在 not_adopted_reason 里以实测反证」,模型拿不出那一类的读数,
第一次提交被退回,来不及重交就按截止线降级。
**怎么判。** 先例的类别 = 知识库目录里写明的专题,并上按先例本身的说法(标题、主因、区分证据开头说本案关键读数的那一段)
推断的专题(common/kb/topics.infer_topics);区分证据里对照别案的列表项、信号里顺带提到的场景不算,否则「定时作业」
这类背景词会把内存类先例拉进每一个跑批问题。本次的类别取宽:台账里已确认实测的类别、指标、文字与来源技能(哪一侧的读数都算,
「等锁会话 0 个」也是锁类读数),以及问题原文,按专题同义词(finding_topics / infer_topics)和更宽的读数线索(READING_CUES)认。
两边有交集,或先例推不出任何类别时,照旧要求;没有交集时不要求。
**只免这一条。** 只免 gate4.precedent_not_adopted(要求采用或反证);先例的禁忌(anti_patterns)、采用了的先例与实测相反
这些核对不变。
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, FrozenSet, Iterable, Mapping, Sequence

from ..kb import topics as kbtopics

# 读数与问题里的类别线索(比专题同义词宽:读数写的是指标与原值,不是现场的叫法)。键是 topics.DEFAULT_TOPICS 的 slug
READING_CUES = {
    "conn": r"连接|会话|connection|session|client|backend",
    "lock": r"锁|阻塞|事务中空闲|空闲事务|idle in transaction|lock|block|deadlock",
    "sql": r"语句|执行计划|SQL|查询|索引|扫描|plan|index|scan|explain",
    "proc": r"过程|函数|procedure|function|proc",
    "wait": r"等待|wait",
    "wal": r"WAL|xlog|检查点|checkpoint|归档|archive|redo",
    "mem": r"内存|memory|memanalyze|mem_|_mem|OOM|缓存命中",
    "vacuum": r"死元组|膨胀|冻结|事务号|vacuum|xid|frozen|freeze|bloat|dead_tup|toast|复制槽|slot",
    "repl": r"主备|备库|备机|复制|standby|replica|replay|recovery|slot",
    "param": r"参数|GUC|配置|config|setting",
    "space": r"空间|磁盘|表空间|容量|disk|space|size",
    "batch": r"跑批|批量|日终|作业|定时任务|job",
}
_CUES = {slug: re.compile(rx, re.I) for slug, rx in READING_CUES.items()}


def _taxonomy(cat: Any) -> Sequence[kbtopics.Topic]:
    return tuple(getattr(cat, "topics", ()) or ()) or kbtopics.DEFAULT_TOPICS


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return " ".join(_text(v) for v in value)
    if isinstance(value, Mapping):
        return json.dumps(value, ensure_ascii=False)
    return "" if value is None else str(value)


def _infer(text: str, taxonomy: Sequence[kbtopics.Topic]) -> FrozenSet[str]:
    return frozenset(kbtopics.infer_topics(text, taxonomy, limit=len(taxonomy)))


def precedent_topics(case: Mapping[str, Any], cat: Any = None) -> FrozenSet[str]:
    """先例的类别:目录里写明的专题,并上按标题、主因、本案关键读数推断的专题。"""
    from .kb_policy import _key_reading
    taxonomy = _taxonomy(cat)
    entry = cat.by_id().get(case.get("id")) if cat is not None and hasattr(cat, "by_id") else None
    declared = () if entry is None or getattr(entry, "topics_inferred", True) else entry.topics
    own = " ".join((_text(case.get("title")), _text(case.get("primary_factor")), _key_reading(case)))
    return (frozenset(declared) - {kbtopics.OTHER}) | _infer(own, taxonomy)


def _cued(text: str) -> FrozenSet[str]:
    return frozenset(slug for slug, rx in _CUES.items() if rx.search(text))


def _item_topics(item: Any, taxonomy: Sequence[kbtopics.Topic]) -> FrozenSet[str]:
    fields = [str(getattr(item, k, "") or "") for k in ("category", "metric", "summary", "source")]
    category, metric, summary, _source = fields
    text = " ".join(fields)
    return frozenset(kbtopics.finding_topics(metric, category, summary, taxonomy)) | _infer(text, taxonomy) | _cued(text)


def ledger_topics(ledger: Any, cat: Any = None) -> FrozenSet[str]:
    """本次的类别:已确认实测(哪一侧的读数都算,「等锁会话 0 个」也是锁类读数)与问题原文的专题。"""
    taxonomy = _taxonomy(cat)
    items: Iterable[Any] = getattr(ledger, "items", ()) or ()
    measured = [it for it in items if getattr(it, "kind", "measured") == "measured" and getattr(it, "confirmed", True)]
    query = str(getattr(ledger, "query_text", "") or "")
    out = _infer(query, taxonomy) | _cued(query)
    for item in measured:
        out |= _item_topics(item, taxonomy)
    return out


def out_of_scope(case: Mapping[str, Any], scope: FrozenSet[str], cat: Any = None) -> bool:
    """先例推得出类别、而本次的类别(ledger_topics)与之没有交集。"""
    own = precedent_topics(case, cat)
    return bool(own) and not (own & scope)


def lazy_scope(ledger: Any, cat: Any = None) -> Callable[[], FrozenSet[str]]:
    """按需算一次本次的类别(没有高分未采用的先例时不算)。"""
    cache: dict = {}

    def get() -> FrozenSet[str]:
        if "scope" not in cache:
            cache["scope"] = ledger_topics(ledger, cat)
        return cache["scope"]
    return get
