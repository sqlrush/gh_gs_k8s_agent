"""第 1 轮健康发现 → 现象画像的主题与健康复核方向(v1.7.0 巡检)。

**为什么只看「需处理」的发现。** 健康检查的原始发现里混着环境事实(单机、未开归档)、已知误报
(小表死元组、运维 DDL 算进慢 SQL)和豁免项。把它们也折进画像,L2/L3 的画像会被噪音撑大,
首诊又回到「全开」;所以先过 finding_triage 的四桶分级,只有 actionable 桶的发现才推主题和复核方向。

两张表都按发现代码(Finding.code,稳定的对外标识)认,前缀匹配;一条发现可以推出多个主题。
主题常量取 common/triage/switches.py,复核方向取 common/triage/dispatch.py,这里不另起名字。
"""
from __future__ import annotations

import re
from typing import Any, FrozenSet, Iterable, Mapping, Pattern, Sequence, Tuple

from .. import finding_triage as ftri
from ..triage import dispatch as tdispatch
from ..triage import switches as tsw

# (代码的正则, 推出的主题)。顺序无关:命中几条就并几条
_TOPIC_RULES: Tuple[Tuple[Pattern[str], FrozenSet[str]], ...] = (
    (re.compile(r"^(?:HOST_CPU|DBTIME_CPU|ACTIVE_SQL_HOT|SLOWSQL_LOW_CPU)"), frozenset({tsw.TOPIC_CPU})),
    (re.compile(r"^(?:SLOWSQL|SLOW_SQL|TOPSQL)"), frozenset({tsw.TOPIC_SLOW, tsw.TOPIC_STATS, tsw.TOPIC_CPU})),
    (re.compile(r"^STALE_STATS"), frozenset({tsw.TOPIC_STATS})),
    (re.compile(r"^(?:CONN_|THREAD_POOL|MEM_CONN)"), frozenset({tsw.TOPIC_CONN})),
    (re.compile(r"^(?:LOCK_|WIN_DEADLOCK|DEADLOCK|XACT_|PREPARED_XACT|LWLOCK)"), frozenset({tsw.TOPIC_LOCK})),
    (re.compile(r"^ACTIVE_HIGH"), frozenset({tsw.TOPIC_LOCK, tsw.TOPIC_CONN, tsw.TOPIC_CPU})),
    (re.compile(r"^(?:WAIT_|WIN_WAIT)"), frozenset({tsw.TOPIC_LOCK, tsw.TOPIC_IO})),
    (re.compile(r"^(?:REPL_|STANDBY_|WAL_SLOT|SYNC_COMMIT)"), frozenset({tsw.TOPIC_REPLICATION})),
    (re.compile(r"^(?:CACHE_LOW|WIN_CACHE_LOW|CKPT_|WIN_CKPT|DBTIME_IO|WIN_TEMP_SPILL|WAL_RATE)"),
     frozenset({tsw.TOPIC_IO})),
    (re.compile(r"^MEM_"), frozenset({tsw.TOPIC_MEMORY})),
)

# (代码的正则, 健康复核方向)
_FOCUS_RULES: Tuple[Tuple[Pattern[str], str], ...] = (
    (re.compile(r"^(?:LOCK_|WAIT_|WIN_WAIT|XACT_|PREPARED_XACT|ACTIVE_HIGH|ACTIVE_SQL_HOT|THREAD_POOL|"
                r"LWLOCK|CONN_HIGH|DEADLOCK|WIN_DEADLOCK)"), tdispatch.HEALTH_FOCUS_WAIT),
    (re.compile(r"^(?:VACUUM_|BLOAT_|DEAD_|WAL_SLOT)"), tdispatch.HEALTH_FOCUS_VACUUM),
)

# 发现代码 → 知识库检索用的中文说法(画像的 kb_terms)。只收最能区分现象的几类,其余靠首诊自己的特征词
_KB_TERM_RULES: Tuple[Tuple[Pattern[str], str], ...] = (
    (re.compile(r"^(?:LOCK_|WIN_DEADLOCK|DEADLOCK)"), "锁等待"),
    (re.compile(r"^XACT_"), "长事务"),
    (re.compile(r"^(?:SLOWSQL|SLOW_SQL|TOPSQL)"), "慢SQL"),
    (re.compile(r"^STALE_STATS"), "统计信息"),
    (re.compile(r"^(?:HOST_CPU|DBTIME_CPU)"), "CPU高"),
    (re.compile(r"^(?:CONN_|THREAD_POOL)"), "连接数"),
    (re.compile(r"^(?:REPL_|STANDBY_)"), "主备延迟"),
    (re.compile(r"^WAL_SLOT"), "复制槽"),
    (re.compile(r"^(?:VACUUM_|BLOAT_|DEAD_)"), "膨胀"),
    (re.compile(r"^MEM_"), "内存"),
    (re.compile(r"^(?:CKPT_|WIN_CKPT|WAL_RATE)"), "检查点"),
)


def finding_code(finding: Any) -> str:
    """发现代码:健康检查 JSON 里的字典或 common.finding.Finding 对象都认;都没有返回空串。"""
    raw = finding.get("code") if isinstance(finding, Mapping) else getattr(finding, "code", "")
    return str(raw or "").strip().upper()


def actionable(findings: Sequence[Any]) -> Tuple[Any, ...]:
    """只留 finding_triage 判为「需处理」的发现(环境事实、观察项、豁免项不推画像)。"""
    if findings is None:
        return ()
    if isinstance(findings, (str, bytes, Mapping)):
        raise TypeError("first_findings 须为发现的列表,收到 %s" % type(findings).__name__)
    graded = ftri.classify_findings(list(findings))
    return tuple(cf.finding for cf in graded.actionable)


def topics_of(findings: Iterable[Any]) -> FrozenSet[str]:
    return frozenset(t for code in _codes(findings) for rx, topics in _TOPIC_RULES if rx.search(code)
                     for t in topics)


def health_focus_of(findings: Iterable[Any]) -> FrozenSet[str]:
    return frozenset(focus for code in _codes(findings) for rx, focus in _FOCUS_RULES if rx.search(code))


def kb_terms_of(findings: Iterable[Any]) -> Tuple[str, ...]:
    terms = (term for code in _codes(findings) for rx, term in _KB_TERM_RULES if rx.search(code))
    return tuple(dict.fromkeys(terms))


def _codes(findings: Iterable[Any]) -> Tuple[str, ...]:
    return tuple(c for c in (finding_code(f) for f in findings or ()) if c)
