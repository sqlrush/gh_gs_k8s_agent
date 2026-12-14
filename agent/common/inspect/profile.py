"""现象画像(设计 §3.6):决定巡检首诊开哪几路采集、知识库用哪些说法检索。

**为什么要画像。** 1.6.2 的首诊有六路采集靠原话打开(问 CPU 才排 CPU 榜……),巡检常常没有原话。
画像把「这次要看哪些现象」收成 common/triage/switches.py 的主题集合,交给 pack.collect_triage(profile=…):
  · L0/L1(只给了实例 / 实例 + 时间窗或一句泛泛的话):上下文不足,全开(all_on),宁可多采不漏;
  · L2/L3(带告警 / 带具体线索):主题由告警、线索、原话与第 1 轮「需处理」的健康发现推出,只开相关的几路;
    什么都推不出来(告警认不出、线索为空)时退回全开,并在 reason 里写明 —— 不能因为画像空就少采。

kb_terms 是给知识库检索的说法(告警指标名、线索、发现对应的现象词),首诊把它和特征词一起用,
不再依赖原话。health_focus 是第 1 轮健康发现指向的复核方向(dispatch 的 B_HEALTH_WAIT / B_HEALTH_VAC)。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, FrozenSet, Mapping, Optional, Sequence, Tuple

from ..triage import switches as tsw
from . import alert_metrics, levels, profile_health

MAX_KB_TERMS = 8
MAX_TERM_CHARS = 40

# 线索键 → 主题。线索里给了语句号,多半是问某条语句慢;给了表,多半是统计失真、读写重或锁在这张表上;
# 给了会话号,多半是问它在等谁、在占 CPU。没登记的键不推主题(仍进 kb_terms)
_HINT_TOPICS: Mapping[str, FrozenSet[str]] = {
    "sql_id": frozenset({tsw.TOPIC_SLOW, tsw.TOPIC_CPU, tsw.TOPIC_STATS}),
    "unique_sql_id": frozenset({tsw.TOPIC_SLOW, tsw.TOPIC_CPU, tsw.TOPIC_STATS}),
    "table": frozenset({tsw.TOPIC_STATS, tsw.TOPIC_IO, tsw.TOPIC_LOCK}),
    "pid": frozenset({tsw.TOPIC_LOCK, tsw.TOPIC_CPU}),
    "sessionid": frozenset({tsw.TOPIC_LOCK, tsw.TOPIC_CPU}),
}
# 线索里只有这些键的值适合当检索词(语句号、会话号是数字,检索不到东西)
_HINT_TERM_KEYS = ("table", "app", "application", "schema", "event", "wait_event")


@dataclass(frozen=True)
class Profile:
    level: str
    all_on: bool
    topics: FrozenSet[str]
    kb_terms: Tuple[str, ...]
    reason: str
    # 扩展字段(有默认值,不影响按五个字段构造):第 1 轮需处理的健康发现指向的复核方向
    health_focus: FrozenSet[str] = frozenset()

    def __post_init__(self) -> None:
        if self.level not in levels.LEVELS:
            raise ValueError("画像级别须为 %s 之一,收到 %r" % ("/".join(levels.LEVELS), self.level))
        object.__setattr__(self, "topics", frozenset(self.topics))
        object.__setattr__(self, "kb_terms", tuple(self.kb_terms))
        object.__setattr__(self, "health_focus", frozenset(self.health_focus))
        tsw.from_topics(self.topics)          # 未登记的主题名直接报错(画像侧的 bug,不能静默关掉开关)

    def to_dict(self) -> dict:
        return {"level": self.level, "all_on": self.all_on, "topics": sorted(self.topics),
                "kb_terms": list(self.kb_terms), "reason": self.reason, "health_focus": sorted(self.health_focus)}


def build_profile(level: str, text: str, alert: Optional[Mapping], hints: Mapping,
                  first_findings: Sequence[Any] = ()) -> Profile:
    """按级别与触发内容生成画像。级别、告警、线索的类型不对直接抛错(编排层的 bug,不猜)。"""
    _check_inputs(level, text, alert, hints)
    findings = profile_health.actionable(first_findings or ())
    focus = profile_health.health_focus_of(findings)
    metric = alert_metrics.match(alert)
    terms = _kb_terms(text, alert, metric, hints or {}, findings)
    if level in (levels.L0, levels.L1):
        return Profile(level, True, tsw.ALL_TOPICS, terms,
                       "%s:上下文不足,首诊各路采集全开" % levels.LABELS[level], focus)
    parts = _topic_parts(text, alert, metric, hints or {}, findings)
    topics = frozenset(t for _, got in parts for t in got)
    if not topics:
        return Profile(level, True, tsw.ALL_TOPICS, terms, _fallback_reason(level, alert, metric), focus)
    said = ";".join("%s → %s" % (src, "、".join(sorted(got))) for src, got in parts if got)
    return Profile(level, False, topics, terms, "%s:只开相关几路采集(%s)" % (levels.LABELS[level], said), focus)


def _check_inputs(level: Any, text: Any, alert: Any, hints: Any) -> None:
    if level not in levels.LEVELS:
        raise ValueError("画像级别须为 %s 之一,收到 %r" % ("/".join(levels.LEVELS), level))
    if text is not None and not isinstance(text, str):
        raise TypeError("text 须为字符串,收到 %s" % type(text).__name__)
    if alert is not None and not isinstance(alert, Mapping):
        raise TypeError("alert 须为对象(键值表),收到 %s" % type(alert).__name__)
    if hints is not None and not isinstance(hints, Mapping):
        raise TypeError("hints 须为对象(键值表),收到 %s" % type(hints).__name__)


def _topic_parts(text: str, alert: Optional[Mapping], metric: Optional[alert_metrics.AlertMetric],
                 hints: Mapping, findings: Sequence[Any]) -> Tuple[Tuple[str, FrozenSet[str]], ...]:
    """各来源分别推出的主题,reason 里逐一写明「哪个来源开了哪几路」。"""
    alert_said = tsw.topics_from_text(_alert_words(alert)) if alert else frozenset()
    alert_topics = (metric.topics if metric is not None else frozenset()) | alert_said
    hint_topics = frozenset(t for key in hints if _has_value(hints, key)
                            for t in _HINT_TOPICS.get(str(key).strip().lower(), ()))
    return (
        ("告警「%s」" % _alert_name(alert, metric), alert_topics),
        ("线索", hint_topics),
        ("原话", tsw.topics_from_text(text or "")),
        ("第 1 轮健康发现", profile_health.topics_of(findings)),
    )


def _fallback_reason(level: str, alert: Optional[Mapping], metric: Optional[alert_metrics.AlertMetric]) -> str:
    if alert and metric is None:
        why = "告警「%s」的指标认不出" % _alert_name(alert, None)
    else:
        why = "告警、线索与第 1 轮发现都推不出要看的现象"
    return "%s:%s,首诊各路采集全开" % (levels.LABELS[level], why)


def _kb_terms(text: str, alert: Optional[Mapping], metric: Optional[alert_metrics.AlertMetric],
              hints: Mapping, findings: Sequence[Any]) -> Tuple[str, ...]:
    """知识库检索词:告警指标(表里的中文名)、告警名、线索里能检索的值、发现对应的现象词。原话由首诊自己并进去。"""
    raw = []
    if metric is not None:
        raw.append(metric.label)
    if alert:
        raw.append(str(alert.get("name") or ""))
    raw.extend(str(hints.get(k) or "") for k in _HINT_TERM_KEYS)
    raw.extend(profile_health.kb_terms_of(findings))
    terms = (t.strip()[:MAX_TERM_CHARS] for t in raw)
    return tuple(dict.fromkeys(t for t in terms if t))[:MAX_KB_TERMS]


def _alert_words(alert: Mapping) -> str:
    return " ".join(str(alert.get(k) or "") for k in ("name", "title", "summary"))


def _alert_name(alert: Optional[Mapping], metric: Optional[alert_metrics.AlertMetric]) -> str:
    if alert:
        name = str(alert.get("name") or alert.get("metric") or "").strip()
        if name:
            return name[:MAX_TERM_CHARS]
    return metric.label if metric is not None else "无"


def _has_value(hints: Mapping, key: Any) -> bool:
    return bool(str(hints.get(key) or "").strip())
