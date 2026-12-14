"""统一时间线、因果时序检验与数据可信度评估 —— 纯函数模块,无外部 I/O。

将环境启动/统计重置点、近期 DDL/统计/参数变更、WDR 快照拐点、阻塞根事务起点与慢 SQL 首现时间
归一化至东八区(+08:00)统一时间轴,检验「原因不晚于症状」的因果时序,并标注跨重启、统计过短与采样覆盖度。
"""
from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]
    ZoneInfoNotFoundError = Exception  # type: ignore[assignment]

TZ_SHANGHAI = _dt.timezone(_dt.timedelta(hours=8))
_TZ_COMPACT_RE = re.compile(r"([+-]\d{2})(\d{2})$")
_TZ_SHORT_RE = re.compile(r"([+-]\d{2})$")
_STATS_MIN_AGE_HOURS = 1.0
_COVERAGE_WARN_FLOOR = 0.80


def resolve_tz(tz_name: str = "") -> _dt.tzinfo:
    """将数据库 TimeZone 字符串解析为 tzinfo;无法识别时默认东八区(+08:00)。"""
    raw = str(tz_name or "").strip()
    if not raw:
        return TZ_SHANGHAI
    up = raw.upper()
    if up in ("UTC", "GMT", "UTC+0", "GMT+0", "Z"):
        return _dt.timezone.utc
    if up in ("PRC", "ASIA/SHANGHAI", "CST", "UTC+8", "GMT+8", "+08:00", "+0800"):
        return TZ_SHANGHAI
    m = re.fullmatch(r"([+-])(\d{1,2})(?::?(\d{2}))?", raw)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hrs, mins = int(m.group(2)), int(m.group(3) or "0")
        return _dt.timezone(_dt.timedelta(minutes=sign * (hrs * 60 + mins)))
    if ZoneInfo is not None:
        try:
            return ZoneInfo(raw)
        except ZoneInfoNotFoundError:
            pass
    return TZ_SHANGHAI


@dataclass(frozen=True)
class TimelineEvent:
    """时间轴上的单个归一化事实节点。"""
    ts: str
    epoch: float
    source: str
    category: str
    summary: str
    objects: Tuple[str, ...] = ()
    evidence_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ts": self.ts,
            "source": self.source,
            "category": self.category,
            "summary": self.summary,
            "objects": list(self.objects),
            "evidence_id": self.evidence_id,
        }


@dataclass(frozen=True)
class CausalCheck:
    """单对「原因 -> 症状」的时序先后校验结论。"""
    cause_id: str
    symptom_id: str
    valid: bool
    delta_seconds: Optional[float]
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cause_id": self.cause_id,
            "symptom_id": self.symptom_id,
            "valid": self.valid,
            "delta_seconds": self.delta_seconds,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ReliabilityInfo:
    """评估窗口的数据可信度评估结果(对应证据台账 reliability 字段)。"""
    stats_reset_at: str = ""
    start_time: str = ""
    crosses_restart: bool = False
    stats_age_hours: Optional[float] = None
    sampling_coverage: str = ""
    warnings: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "stats_reset_at": self.stats_reset_at,
            "start_time": self.start_time,
            "crosses_restart": self.crosses_restart,
            "stats_age_hours": self.stats_age_hours,
            "sampling_coverage": self.sampling_coverage,
            "warnings": list(self.warnings),
        }


def parse_ts(raw: Any, *, default_tz: Optional[_dt.tzinfo] = None) -> Optional[_dt.datetime]:
    """解析常见时间串并归一化到东八区(+08:00);无时区串按 default_tz(默认东八区)解释。"""
    src_tz = default_tz or TZ_SHANGHAI
    if isinstance(raw, _dt.datetime):
        return raw.astimezone(TZ_SHANGHAI) if raw.tzinfo else raw.replace(tzinfo=src_tz).astimezone(TZ_SHANGHAI)
    text = str(raw or "").strip()
    if not text:
        return None
    norm = text.replace("/", "-")
    if norm.endswith(("Z", "z")):
        norm = norm[:-1] + "+00:00"
    elif _TZ_COMPACT_RE.search(norm):
        norm = _TZ_COMPACT_RE.sub(r"\1:\2", norm)
    elif _TZ_SHORT_RE.search(norm) and "T" in norm.upper() or (len(norm) >= 19 and _TZ_SHORT_RE.search(norm)):
        norm = _TZ_SHORT_RE.sub(r"\1:00", norm)
    try:
        dt = _dt.datetime.fromisoformat(norm)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt = _dt.datetime.strptime(norm[:19], fmt)
                break
            except ValueError:
                continue
        else:
            return None
    return dt.astimezone(TZ_SHANGHAI) if dt.tzinfo else dt.replace(tzinfo=src_tz).astimezone(TZ_SHANGHAI)


def format_ts(dt: _dt.datetime) -> str:
    """格式化为统一东八区时间串 YYYY-MM-DD HH:MM:SS+08:00。"""
    local = dt.astimezone(TZ_SHANGHAI) if dt.tzinfo else dt.replace(tzinfo=TZ_SHANGHAI)
    return local.strftime("%Y-%m-%d %H:%M:%S+08:00")


def make_event(
    raw_ts: Any,
    *,
    source: str,
    category: str,
    summary: str,
    objects: Sequence[str] = (),
    evidence_id: str = "",
    db_timezone: str = "",
) -> Optional[TimelineEvent]:
    """由原始时间串构造归一化 TimelineEvent;时间不可解析时返回 None。"""
    dt = parse_ts(raw_ts, default_tz=resolve_tz(db_timezone))
    if dt is None:
        return None
    objs = tuple(str(o).strip() for o in objects if str(o).strip())
    return TimelineEvent(
        ts=format_ts(dt),
        epoch=dt.timestamp(),
        source=str(source or "").strip(),
        category=str(category or "other").strip(),
        summary=str(summary or "").strip(),
        objects=objs,
        evidence_id=str(evidence_id or "").strip(),
    )


def build_timeline(events: Iterable[Optional[TimelineEvent]]) -> Tuple[TimelineEvent, ...]:
    """过滤空项并按统一时间戳升序排序(确定性次序)。"""
    valid = [e for e in events if e is not None]
    valid.sort(key=lambda e: (e.epoch, e.category, e.source, e.evidence_id, e.summary))
    return tuple(valid)


def check_causality(
    cause_ts: Any,
    symptom_ts: Any,
    *,
    cause_id: str = "cause",
    symptom_id: str = "symptom",
    tolerance_s: float = 0.0,
) -> CausalCheck:
    """检验因果先后:原因发生时间必须不晚于症状拐点时间(允许给定采样漂移容差)。"""
    c_dt = parse_ts(cause_ts)
    s_dt = parse_ts(symptom_ts)
    if c_dt is None or s_dt is None:
        return CausalCheck(
            cause_id=cause_id,
            symptom_id=symptom_id,
            valid=False,
            delta_seconds=None,
            reason="原因或症状时间戳缺失/无法解析，无法确认因果先后",
        )
    delta = round((s_dt - c_dt).total_seconds(), 2)
    tol = abs(float(tolerance_s or 0.0))
    if delta >= -tol:
        note = "原因早于症状 %.1f 秒" % delta if delta >= 0 else "时间差 %.1f 秒(在 %.1f 秒采样容差内)" % (delta, tol)
        return CausalCheck(cause_id=cause_id, symptom_id=symptom_id, valid=True, delta_seconds=delta, reason=note)
    return CausalCheck(
        cause_id=cause_id,
        symptom_id=symptom_id,
        valid=False,
        delta_seconds=delta,
        reason="原因时间晚于症状拐点 %.1f 秒，因果时序不成立" % abs(delta),
    )


def _fmt_coverage(wdr_coverage: Optional[float], asp_coverage: Optional[float]) -> Tuple[str, List[str]]:
    parts: List[str] = []
    warns: List[str] = []
    for label, val in (("wdr", wdr_coverage), ("gs_asp", asp_coverage)):
        if val is None:
            continue
        ratio = max(0.0, min(1.0, float(val)))
        parts.append("%s:%d%%" % (label, int(round(ratio * 100))))
        if ratio < _COVERAGE_WARN_FLOOR:
            warns.append("%s 采样覆盖率偏低(%d%%)，历史区间可能存在缺失" % (label, int(round(ratio * 100))))
    return ", ".join(parts), warns


def assess_reliability(
    *,
    start_time: Any = "",
    stats_reset_at: Any = "",
    eval_begin: Any = "",
    eval_end: Any = "",
    wdr_coverage: Optional[float] = None,
    asp_coverage: Optional[float] = None,
    now: Optional[_dt.datetime] = None,
    db_timezone: str = "",
) -> ReliabilityInfo:
    """评估当前诊断窗口的数据可信度:跨重启、统计重置、统计起点过短与采样覆盖率。"""
    warnings: List[str] = []
    tz = resolve_tz(db_timezone)
    st_dt = parse_ts(start_time, default_tz=tz)
    rst_dt = parse_ts(stats_reset_at, default_tz=tz)
    b_dt = parse_ts(eval_begin, default_tz=tz)
    e_dt = parse_ts(eval_end, default_tz=tz)
    ref_now = parse_ts(now, default_tz=tz) if now is not None else (e_dt or _dt.datetime.now(TZ_SHANGHAI))

    crosses_restart = False
    if st_dt is not None and b_dt is not None and e_dt is not None and b_dt < st_dt <= e_dt:
        crosses_restart = True
        warnings.append("评估窗口跨越实例重启(%s)，累计计数差值不可直接相减" % format_ts(st_dt))

    if rst_dt is not None and b_dt is not None and e_dt is not None and b_dt < rst_dt <= e_dt:
        warnings.append("评估窗口内发生过统计信息重置(%s)，前后累计值不可直接比较" % format_ts(rst_dt))

    anchor = rst_dt or st_dt
    age_h: Optional[float] = None
    if anchor is not None and ref_now is not None:
        age_h = round(max(0.0, (ref_now - anchor).total_seconds() / 3600.0), 2)
        if age_h < _STATS_MIN_AGE_HOURS:
            warnings.append("统计累计时长仅 %.2f 小时(<1 小时)，累计型指标参考性有限" % age_h)

    cov_text, cov_warns = _fmt_coverage(wdr_coverage, asp_coverage)
    warnings.extend(cov_warns)

    return ReliabilityInfo(
        stats_reset_at=format_ts(rst_dt) if rst_dt else str(stats_reset_at or ""),
        start_time=format_ts(st_dt) if st_dt else str(start_time or ""),
        crosses_restart=crosses_restart,
        stats_age_hours=age_h,
        sampling_coverage=cov_text,
        warnings=tuple(warnings),
    )
