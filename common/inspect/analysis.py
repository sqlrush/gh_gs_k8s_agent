"""编排层到分析模块(现象画像、拐点定位、告警核实)的桥。

分析模块(profile.py / onset.py / alertcheck.py)由分析组维护,编排只按约定的签名调用:
  build_profile(level, text, alert, hints, first_findings=()) -> Profile
  detect_onset(runner, mgmt, window_start, window_end, focus=()) -> Onset
  verify_alert(alert, runner, mgmt, db_now) -> AlertVerdict

**为什么要一层桥。** 三个模块与编排并行开发,任何一个还没就绪、或某次调用抛了异常,都不能让整次巡检失败:
这里统一把「没装上」「抛异常」收成 Bridged(value=None, error=说明),编排据此把这一项记进「查不了的部分」。
"""
from __future__ import annotations

import dataclasses
import importlib
from typing import Any, Callable, Mapping, Optional, Sequence, Tuple

PROFILE, ONSET, ALERTCHECK = "profile", "onset", "alertcheck"
UNAVAILABLE = "分析模块未就绪"


@dataclasses.dataclass(frozen=True)
class Bridged:
    name: str
    value: Any = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.value is not None and not self.error


def _function(module: str, attr: str) -> Optional[Callable[..., Any]]:
    try:
        mod = importlib.import_module("%s.%s" % (__package__, module))
    except ImportError:
        return None
    fn = getattr(mod, attr, None)
    return fn if callable(fn) else None


def _call(name: str, module: str, attr: str, *args: Any, **kwargs: Any) -> Bridged:
    fn = _function(module, attr)
    if fn is None:
        return Bridged(name, error=UNAVAILABLE)
    try:
        return Bridged(name, value=fn(*args, **kwargs))
    except Exception as exc:          # noqa: BLE001 —— 分析模块的异常只让这一项降级,不拖垮整次巡检
        return Bridged(name, error="%s：%s" % (type(exc).__name__, str(exc)[:120]))


def build_profile(level: str, text: str, alert: Mapping[str, Any], hints: Mapping[str, Any],
                  first_findings: Sequence[Any] = ()) -> Bridged:
    return _call(PROFILE, "profile", "build_profile", level, text, dict(alert), dict(hints),
                 first_findings=tuple(first_findings))


def detect_onset(runner: Any, mgmt: Any, window_start: str, window_end: str, focus: Sequence[str] = ()) -> Bridged:
    return _call(ONSET, "onset", "detect_onset", runner, mgmt, window_start, window_end, focus=tuple(focus))


def verify_alert(alert: Mapping[str, Any], runner: Any, mgmt: Any, db_now: str) -> Bridged:
    return _call(ALERTCHECK, "alertcheck", "verify_alert", dict(alert), runner, mgmt, db_now)


def facts_of(bridged: Bridged) -> Tuple[Any, ...]:
    """Onset / AlertVerdict 带出的 Fact(没有就空)。"""
    return tuple(getattr(bridged.value, "facts", ()) or ()) if bridged.ok else ()


def focus_of(profile: Any, alert: Optional[Mapping[str, Any]] = None) -> Tuple[str, ...]:
    """拐点定位的关注面:告警指标排最前,再接画像主题(排序后,同样的输入每次查同样的曲线)。

    画像全开(L0/L1 上下文不足)时不传主题 —— 八个主题全塞进去会把默认的 CPU / 内存 / IO 挤出指标上限。
    """
    metric = _alert_metric_key(alert)
    all_on = profile is None or getattr(profile, "all_on", False)
    topics = () if all_on else tuple(sorted(getattr(profile, "topics", ()) or ()))
    return ((metric,) if metric else ()) + topics


def _alert_metric_key(alert: Optional[Mapping[str, Any]]) -> str:
    if not alert:
        return ""
    try:
        from . import alert_metrics
        hit = alert_metrics.match(alert)
    except Exception:                 # noqa: BLE001 —— 认不出告警指标只少一个关注面,不影响拐点定位
        return ""
    return hit.key if hit is not None else ""


def _shape_text(shape: str) -> str:
    try:
        from .onset import SHAPE_TEXT
    except ImportError:
        return shape
    return SHAPE_TEXT.get(shape, shape)


def onset_text(onset: Any) -> str:
    """推断起点的写法:「约从 X 开始」+ 依据(设计 §6 第 5 条)。没找到拐点时如实说。"""
    if onset is None or not getattr(onset, "found", False):
        basis = str(getattr(onset, "basis", "") or "") if onset is not None else ""
        return "这段时间没有明显的拐点" + ("（%s）" % basis if basis else "")
    db_at, api_at = getattr(onset, "db_at", ""), getattr(onset, "platform_at", "")
    if getattr(onset, "agree", False) or not (db_at and api_at):
        head = "约从 %s 开始" % (db_at or api_at)
    else:
        head = "库内约从 %s 开始，平台监控约从 %s 开始" % (db_at, api_at)
    shape, basis = _shape_text(str(getattr(onset, "shape", "") or "")), getattr(onset, "basis", "")
    return head + "".join("，%s" % x for x in (shape, basis) if x)
