"""告警核实(设计 §3.5):告警是待核实的说法,结论四选一。

  confirmed        成立且持续:此刻库内口径仍越过阈值(库内没有这一口径时看平台此刻值,再没有看平台告警是否仍激活);
  recovered        已自行恢复:此刻没越线,但平台告警记录或监控曲线证明告警期间确实越过;
  not_reproduced   库内未复现:此刻没越线,也找不到它越过的记录(平台侧未开通时只能说到「此刻没越线」);
  metric_mismatch  口径不一致:告警那一侧确实越线,但库内同一现象的那一半不高(如主机 CPU 96%、库内 CPU 20%),
                   或平台此刻越线而库内此刻没有 —— 两侧数字并列给出。

**为什么不强判口径不一致。** 平台侧未开通(没有管控会话、接口未登记、调用失败)时只按库内口径判,
basis 开头写明「平台侧未开通，只按库内口径判」;「平台没数」不是「平台与库内不一致」。
口径不一致只在两侧都有数、或登记了「同一现象在库内的那一半」(alert_metrics.mismatch_probe)且取到时才判。
累计量只看增量(alert_probe.py);证据时间按数据库时钟。
"""
from __future__ import annotations

import dataclasses
import re
import time
from datetime import datetime
from typing import Any, Callable, Mapping, Optional, Tuple

from ..grmp.errors import NOT_ENABLED
from . import alert_metrics as am
from . import alert_platform, alert_probe, metric_units
from . import facts as F

CONFIRMED, RECOVERED, NOT_REPRODUCED, METRIC_MISMATCH = "confirmed", "recovered", "not_reproduced", "metric_mismatch"
VERDICTS = (CONFIRMED, RECOVERED, NOT_REPRODUCED, METRIC_MISMATCH)
MISMATCH_SHARE = 0.5        # 库内那一半不到阈值的一半,才说「告警那一侧的高不是库造成的」
VALUE_AS_THRESHOLD = 0.9    # 告警没写阈值时,按告警值的九成(过低类按 1/0.9)当越线线
PLATFORM_OFF = "平台侧未开通，只按库内口径判"
_TS = "%Y-%m-%d %H:%M:%S"
_NUM = re.compile(r"-?\d+(?:\.\d+)?")


@dataclasses.dataclass(frozen=True)
class AlertVerdict:
    verdict: str
    metric: str
    db_value: str
    platform_value: str
    threshold: str
    alarm_record: Optional[Mapping]
    basis: str
    facts: Tuple[F.Fact, ...]
    # 归因用(load_attribution):对照用的平台曲线、同一现象在库内的那一半;取不到为 None
    curve: Optional[alert_platform.Curve] = None
    half: Optional[alert_probe.Probe] = None


@dataclasses.dataclass(frozen=True)
class _Ctx:
    alert: Mapping[str, Any]
    metric: Optional[am.AlertMetric]
    direction: str
    limit: Optional[float]
    primary: Optional[alert_probe.Probe]
    half: Optional[alert_probe.Probe]           # 同一现象在库内的那一半(mismatch_probe)
    view: alert_platform.PlatformView
    db_now: str

    def breached(self, value: Optional[float]) -> Optional[bool]:
        if value is None or self.limit is None:
            return None
        return value < self.limit if self.direction == am.LOW else value > self.limit


def verify_alert(alert: Mapping, runner: Any, mgmt: Any, db_now: str, *,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> AlertVerdict:
    """alert 是触发报文里的告警对象;db_now 是数据库此刻 'YYYY-MM-DD HH:MM:SS';mgmt 为 None = 平台侧未开通。"""
    _check(alert, db_now)
    ctx = _context(alert, runner, mgmt, db_now, sleep, clock)
    verdict, why = _decide(ctx)
    return AlertVerdict(verdict, _metric_label(ctx), _db_text(ctx), _platform_text(ctx), _threshold_text(ctx),
                        ctx.view.alarm, _platform_prefix(ctx.view) + why, _facts(ctx), ctx.view.curve,
                        ctx.half if ctx.half is not None and ctx.half.ok else None)


def _platform_prefix(view: alert_platform.PlatformView) -> str:
    """平台这一侧一样都没取到时,basis 开头写明只按库内口径判;是没开通还是调用失败分开说。"""
    if view.enabled:
        return ""
    results = [r for r in (view.alarm_res, view.curve_res) if r is not None]
    if not results or all(r.status == NOT_ENABLED for r in results):
        return PLATFORM_OFF + "。"
    why = ";".join("%s %s" % (r.api, r.note or r.status) for r in results)
    return "平台侧没取到(%s)，只按库内口径判。" % why


def parse_number(value: Any) -> Optional[float]:
    """'85%'、'500 个/秒'、'1,200' → 数值;没有数字返回 None。"""
    m = _NUM.search(str(value or "").replace(",", ""))
    return float(m.group(0)) if m else None


def _check(alert: Any, db_now: Any) -> None:
    if not isinstance(alert, Mapping) or not alert:
        raise TypeError("告警核实要一个非空的告警对象,收到 %r" % (alert,))
    try:
        datetime.strptime(str(db_now or ""), _TS)
    except ValueError as exc:
        raise ValueError("db_now 须为数据库时钟 YYYY-MM-DD HH:MM:SS,收到 %r" % (db_now,)) from exc


def _context(alert, runner, mgmt, db_now, sleep, clock) -> _Ctx:
    metric = am.match(alert)
    direction = am.direction_of(alert, metric) if metric is not None else am.HIGH
    keys = [k for k in ((metric.db_probe, metric.mismatch_probe) if metric else ()) if k]
    probes = alert_probe.take(runner, keys, db_now, sleep=sleep, clock=clock) if keys else {}
    view = alert_platform.fetch(mgmt, alert, metric, db_now, direction)
    primary = probes.get(metric.db_probe) if metric and metric.db_probe else None
    half = probes.get(metric.mismatch_probe) if metric and metric.mismatch_probe else None
    return _Ctx(alert, metric, direction, _limit(alert, direction), primary, half, view, db_now)


def _limit(alert: Mapping[str, Any], direction: str) -> Optional[float]:
    thr = parse_number(alert.get("threshold"))
    if thr is not None:
        return thr
    val = parse_number(alert.get("value"))
    if val is None:
        return None
    return val * VALUE_AS_THRESHOLD if direction == am.HIGH else val / VALUE_AS_THRESHOLD


def _db_now_value(ctx: _Ctx) -> Optional[float]:
    p = ctx.primary
    if p is None or not p.ok:
        return None
    pct_asked = "%" in str(ctx.alert.get("threshold") or ctx.alert.get("value") or "")
    return p.pct if pct_asked and p.pct is not None else p.value


def _decide(ctx: _Ctx) -> Tuple[str, str]:
    curve = ctx.view.curve
    now_db = ctx.breached(_db_now_value(ctx))
    now_plat = ctx.breached(curve.now_value) if curve is not None else None
    side_high = now_db if now_db is not None else now_plat
    if side_high and ctx.half is not None and ctx.half.ok and ctx.limit is not None \
            and ctx.half.value < ctx.limit * MISMATCH_SHARE:
        return METRIC_MISMATCH, "%s越过阈值,但%s,远低于阈值 %s —— 告警那一侧的高不是数据库业务造成的" % (
            _side_text(ctx), ctx.half.text, _limit_text(ctx))
    if now_db:
        return CONFIRMED, "此刻仍越过阈值 %s:%s%s" % (_limit_text(ctx), ctx.primary.text, _alarm_tail(ctx))
    if now_db is False and now_plat:
        return METRIC_MISMATCH, "平台此刻 %s 越过阈值 %s,库内此刻没有:%s" % (
            _pv(curve, curve.now_value), _limit_text(ctx), ctx.primary.text)
    if now_db is None and now_plat:
        return CONFIRMED, "库内没有这一口径;平台此刻 %s 越过阈值 %s%s" % (
            _pv(curve, curve.now_value), _limit_text(ctx), _alarm_tail(ctx))
    return _past(ctx, now_db, now_plat)


def _past(ctx: _Ctx, now_db: Optional[bool], now_plat: Optional[bool]) -> Tuple[str, str]:
    """此刻没越线(或量不到):看告警期间是否确实越过。"""
    alarm, curve = ctx.view.alarm, ctx.view.curve
    peak_hit = curve is not None and bool(ctx.breached(curve.peak))
    if now_db is None and now_plat is None:
        if alarm is not None and alarm.get("active"):
            return CONFIRMED, "库内与平台此刻都量不到这一指标;平台告警仍处于激活状态%s" % _alarm_tail(ctx)
        if alarm is None:
            return NOT_REPRODUCED, "库内与平台此刻都量不到这一指标,平台也没有对应的告警记录,无从复现"
    now_text = ctx.primary.text if ctx.primary is not None and ctx.primary.ok else (
        "平台此刻 %s" % _pv(curve, curve.now_value) if curve is not None else "此刻量不到")
    if peak_hit or alarm is not None:
        return RECOVERED, "此刻已回到阈值 %s 以内(%s);%s" % (_limit_text(ctx), now_text, _evidence_of_past(ctx))
    if ctx.view.enabled:
        tail = "平台告警记录与监控曲线里也没有越过的时段"
    else:
        tail = "告警期间的值库内无从回看"
    return NOT_REPRODUCED, "此刻没有越过阈值 %s(%s);%s" % (_limit_text(ctx), now_text, tail)


def _evidence_of_past(ctx: _Ctx) -> str:
    parts = []
    curve, alarm = ctx.view.curve, ctx.view.alarm
    if curve is not None and ctx.breached(curve.peak):
        last = alert_platform.last_breach_at(curve, lambda v: bool(ctx.breached(v)))
        parts.append("平台曲线期间峰值 %s(%s),最后一次越线在 %s" % (_pv(curve, curve.peak), curve.peak_at,
                                                                 last or "未知"))
    if alarm is not None:
        state = "仍激活(平台尚未清除)" if alarm.get("active") else "已清除"
        parts.append("平台告警记录:首次 %s,最近 %s,%s" % (alarm.get("first_alarm_time") or "未知",
                                                   alarm.get("last_alarm_time") or "未知", state))
    return ";".join(parts)


def _alarm_tail(ctx: _Ctx) -> str:
    alarm = ctx.view.alarm
    if alarm is None:
        return ""
    return ";平台告警记录首次 %s、%s" % (alarm.get("first_alarm_time") or "未知",
                                    "仍激活" if alarm.get("active") else "已清除")


def _side_text(ctx: _Ctx) -> str:
    curve = ctx.view.curve
    if curve is not None and ctx.breached(curve.now_value):
        return "平台%s此刻 %s" % (_metric_label(ctx), _pv(curve, curve.now_value))
    return ctx.primary.text if ctx.primary is not None else _metric_label(ctx)


def _fmt(value: Optional[float]) -> str:
    if value is None:
        return "未知"
    return str(int(value)) if float(value).is_integer() else "%.1f" % value


def _pv(curve: Any, value: Optional[float]) -> str:
    """平台读数带单位(「96.2%」);不知道单位就只写数。"""
    return _fmt(value) if value is None else metric_units.attach(_fmt(value), getattr(curve, "unit", ""))


def _limit_text(ctx: _Ctx) -> str:
    """阈值:告警自己写成百分比(「85%」)时带上 %,其余只写数(单位以告警原文为准,不替它补)。"""
    raw = "%s %s" % (ctx.alert.get("threshold") or "", ctx.alert.get("value") or "")
    return _fmt(ctx.limit) + ("%" if ctx.limit is not None and "%" in raw else "")


def _metric_label(ctx: _Ctx) -> str:
    if ctx.metric is not None:
        return ctx.metric.label
    return str(ctx.alert.get("metric") or ctx.alert.get("name") or "认不出的指标")


def _db_text(ctx: _Ctx) -> str:
    texts = [p.text for p in (ctx.primary, ctx.half) if p is not None and p.ok]
    missing = [p.note for p in (ctx.primary, ctx.half) if p is not None and not p.ok and p.note]
    if texts:
        return ";".join(texts)
    if ctx.metric is None:
        return "告警指标认不出,没法对照库内口径"
    if ctx.metric.db_probe is None:
        return "库内没有这一口径"
    return "没取到(%s)" % ";".join(missing) if missing else "没取到"


def _platform_text(ctx: _Ctx) -> str:
    curve = ctx.view.curve
    if curve is not None:
        base = ",告警前基线约 %s" % _pv(curve, curve.base) if curve.base is not None else ""
        return "%s%s 此刻 %s(%s),期间峰值 %s(%s)%s" % (
            curve.metric, " 节点 %s" % curve.node if curve.node else "", _pv(curve, curve.now_value), curve.now_at,
            _pv(curve, curve.peak), curve.peak_at, base)
    res = ctx.view.curve_res
    if res is not None and not res.ok:
        return "没取到(%s)" % (res.note or res.status)
    return "平台侧未开通" if not ctx.view.enabled else "平台没有这一指标的曲线"


def _threshold_text(ctx: _Ctx) -> str:
    raw = str(ctx.alert.get("threshold") or "").strip()
    if raw:
        return raw
    return "未给(按告警值的九成 %s 判)" % _limit_text(ctx) if ctx.limit is not None else "未给"


# 告警核实记进台账的事实都带这个标记(v1.7.0):写作素材据此把它们列为「告警核实依据」、不列进正文禁提
FACT_ROLE = "alert_check"


def _facts(ctx: _Ctx) -> Tuple[F.Fact, ...]:
    out = [F.Fact("sql:" + p.script, p.text, F.SLOT_PHENOMENON, at=ctx.db_now,
                  values={"probe": p.key, "value": p.value, "unit": p.unit, "role": FACT_ROLE})
           for p in (ctx.primary, ctx.half) if p is not None and p.ok]
    alarm, res = ctx.view.alarm, ctx.view.alarm_res
    if alarm is not None and res is not None:
        out.append(F.Fact("api:" + res.api, "平台告警记录「%s」:首次 %s,最近 %s,%s" % (
            alarm.get("alarm_name") or "", alarm.get("first_alarm_time") or "未知", alarm.get("last_alarm_time") or "未知",
            "仍激活" if alarm.get("active") else "已清除"), F.SLOT_TIME, at=_db_time(alarm.get("first_alarm_time")),
            values={**{k: alarm.get(k) for k in ("alarm_id", "status", "active", "severity")}, "role": FACT_ROLE}))
    curve, cres = ctx.view.curve, ctx.view.curve_res
    if curve is not None and cres is not None:
        out.append(F.Fact("api:" + cres.api, "平台监控 " + _platform_text(ctx), F.SLOT_PHENOMENON,
                          at=_db_time(curve.now_at), values={"metric": curve.metric, "node": curve.node,
                                                            "now": curve.now_value, "peak": curve.peak, "role": FACT_ROLE}))
    return tuple(out)


def _db_time(value: Any) -> str:
    text = str(value or "")[:19]
    try:
        datetime.strptime(text, _TS)
    except ValueError:
        return ""
    return text
