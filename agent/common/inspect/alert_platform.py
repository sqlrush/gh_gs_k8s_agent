"""告警核实的平台侧取数(v1.7.0 巡检):平台告警记录与监控曲线。

  · 告警记录(api.tpops.alarm.records):确认这条告警确实在平台上发生过、首次与最近触发时刻、现在是否仍激活。
    先按告警号对(触发报文的 alert.id / alarm_id,或 ref),对不上再按告警名称互相包含认;都认不出不硬配。
  · 监控曲线(api.tpops.monitor.metrics):从告警开始前 LOOKBACK_BEFORE_MIN 分钟到此刻,取告警指标在平台上的曲线,
    给出此刻值、期间峰值及其时刻、告警开始前的基线 —— 与库内口径并排对照,也用来判断「已自行恢复」。
告警里点了节点(alert.node / node_id / node_name / node_ip)时只看那个节点,否则过高类取各节点里最高的一条、过低类取最低的一条。
平台一个指标只回一条、各节点的点按数据 IP 分开:适配层(common/mgmt/metrics.py)已按 IP 归好 node_id / node_role /
node_ip。对不上 IP、又有多个候选节点的点 node_id 为空 —— 分不清是哪台,不参与按节点的对照;只有一个候选节点时
归给它、键名放在 dimension,分组带上 dimension,不同键的点不并成一条曲线。点名节点按节点 ID / IP / 主备角色精确认。
mgmt 为 None 时两样都不取(平台侧未开通),由调用方写明「只按库内口径判」。
"""
from __future__ import annotations

import dataclasses
import statistics
from datetime import datetime, timedelta
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..mgmt import alarms, metric_series
from ..mgmt.result import MgmtResult
from . import alert_metrics as am
from . import metric_units

LOOKBACK_BEFORE_MIN = 30        # 曲线从告警开始前多少分钟取起(基线用)
DEFAULT_LOOKBACK_MIN = 60       # 告警没写开始时刻时,往前看多久
_TS = "%Y-%m-%d %H:%M:%S"
_ID_KEYS = ("id", "alarm_id", "ref")
_NODE_KEYS = ("node", "node_id", "node_name", "node_ip")


@dataclasses.dataclass(frozen=True)
class Curve:
    """平台曲线上这条告警指标的一条(某节点)。时间都是数据库时钟。"""
    metric: str
    node: str
    now_value: float
    now_at: str
    peak: float
    peak_at: str
    base: Optional[float]
    points: Tuple[Tuple[str, float], ...]
    node_ip: str = ""          # 节点的数据 IP(告警里点的是 IP 时按它认)
    node_role: str = ""        # primary / standby(告警里点的是主备角色时按它认)
    unit: str = ""             # 读数的单位(metric_units:平台给的优先,其次常量表;都没有为空)


@dataclasses.dataclass(frozen=True)
class PlatformView:
    alarm_res: Optional[MgmtResult]
    alarm: Optional[Mapping[str, Any]]
    curve_res: Optional[MgmtResult]
    curve: Optional[Curve]

    @property
    def enabled(self) -> bool:
        """平台这一侧至少有一样取到了(告警记录或曲线)。"""
        return any(r is not None and r.ok for r in (self.alarm_res, self.curve_res))


def fetch(mgmt: Any, alert: Mapping[str, Any], metric: Optional[am.AlertMetric], db_now: str,
          direction: str) -> PlatformView:
    if mgmt is None:
        return PlatformView(None, None, None, None)
    start = _window_start(alert, db_now)
    alarm_res = alarms(mgmt, start, db_now)
    curve_res = None
    if metric is not None and metric.platform_metrics:
        curve_res = metric_series(mgmt, start, db_now, metrics=list(metric.platform_metrics[:1]))
    begin = str(alert.get("starts_at") or "")[:19]
    curve = pick_curve(curve_res, _node_of(alert), direction, begin)
    if curve is not None:
        curve = dataclasses.replace(curve, unit=metric_units.unit_of(curve.metric, metric_units.platform_units(mgmt)))
    return PlatformView(alarm_res, find_alarm(alarm_res, alert, metric), curve_res, curve)


def _window_start(alert: Mapping[str, Any], db_now: str) -> str:
    now = datetime.strptime(db_now, _TS)
    try:
        began = datetime.strptime(str(alert.get("starts_at") or "")[:19], _TS)
    except ValueError:
        began = now - timedelta(minutes=DEFAULT_LOOKBACK_MIN - LOOKBACK_BEFORE_MIN)
    return (min(began, now) - timedelta(minutes=LOOKBACK_BEFORE_MIN)).strftime(_TS)


def _node_of(alert: Mapping[str, Any]) -> str:
    return next((str(alert[k]).strip() for k in _NODE_KEYS if str(alert.get(k) or "").strip()), "")


def find_alarm(res: Optional[MgmtResult], alert: Mapping[str, Any],
               metric: Optional[am.AlertMetric]) -> Optional[Mapping[str, Any]]:
    """平台告警记录里对应这条告警的那一条(激活的优先,其次最近触发的)。认不出返回 None。"""
    if res is None or not res.ok or not res.rows:
        return None
    ids = {str(alert.get(k)).strip() for k in _ID_KEYS if str(alert.get(k) or "").strip()}
    by_id = [r for r in res.rows if str(r.get("alarm_id") or "").strip() in ids]
    name = str(alert.get("name") or "").strip()
    by_name = [r for r in res.rows if name and _same_name(name, str(r.get("alarm_name") or ""))]
    by_metric = [r for r in res.rows if metric is not None
                 and metric.pattern.search(str(r.get("alarm_name") or ""))] if not by_name else []
    pool = by_id or by_name or by_metric
    if not pool:
        return None
    recent_first = sorted(pool, key=lambda r: str(r.get("last_alarm_time") or ""), reverse=True)
    return dict(sorted(recent_first, key=lambda r: not r.get("active"))[0])     # 稳定排序:激活的在前


def _same_name(a: str, b: str) -> bool:
    a, b = a.replace(" ", ""), b.replace(" ", "")
    return bool(a and b) and (a in b or b in a)


def pick_curve(res: Optional[MgmtResult], node: str, direction: str, began: str) -> Optional[Curve]:
    """平台曲线 → 对照用的那一条:点了节点看那个节点,否则过高取最高、过低取最低。"""
    if res is None or not res.ok:
        return None
    groups: Dict[Tuple[str, str, str, str], List[Mapping[str, Any]]] = {}
    for r in res.rows:
        if r.get("value") is None or not r.get("time") or not r.get("node_id"):
            continue                    # 宕机时段的空值、归不到节点的点都不参与(见模块说明)
        # 带上 node_ip:单节点实例上 IP 认不出的几条键都归给那个节点、dimension 为空,只能靠 IP 分开
        key = (str(r.get("metric") or ""), str(r["node_id"]), str(r.get("dimension") or ""), str(r.get("node_ip") or ""))
        groups.setdefault(key, []).append(r)
    curves = [_curve_of(key, rows, direction, began) for key, rows in groups.items()]
    if node:
        curves = [c for c in curves if _is_node(c, node)] or curves
    if not curves:
        return None
    return (min if direction == am.LOW else max)(curves, key=lambda c: c.now_value)


def _curve_of(key: Tuple[str, str, str, str], rows: Sequence[Mapping[str, Any]], direction: str, began: str) -> Curve:
    metric, node_id, dim, _ip = key
    pts = sorted((str(r["time"]), float(r["value"])) for r in rows)
    label = "%s(%s)" % (node_id, dim) if dim else node_id
    first = rows[0]
    return dataclasses.replace(_curve(metric, label, pts, direction, began),
                               node_ip=str(first.get("node_ip") or ""), node_role=str(first.get("node_role") or ""))


def _is_node(curve: Curve, node: str) -> bool:
    """告警点名的节点:节点 ID、数据 IP 或主备角色,精确相等才算(不用包含,免得 dn_6001 认成 dn_60011)。"""
    want = node.strip().lower()
    node_id = curve.node.split("(", 1)[0]
    return want in {node_id.lower(), curve.node_ip.lower(), curve.node_role.lower()} - {""}


def _curve(metric: str, node: str, pts: Sequence[Tuple[str, float]], direction: str, began: str) -> Curve:
    after = [p for p in pts if not began or p[0] >= began] or list(pts)
    peak = (min if direction == am.LOW else max)(after, key=lambda p: p[1])
    before = [v for t, v in pts if began and t < began]
    base = round(statistics.median(before), 2) if before else None
    return Curve(metric, node, pts[-1][1], pts[-1][0], peak[1], peak[0], base, tuple(pts))


def last_breach_at(curve: Curve, breached) -> str:
    """曲线上最后一个越过阈值的时刻(判「已自行恢复」时给出大致的恢复时刻)。没有返回空串。"""
    hits = [t for t, v in curve.points if breached(v)]
    return hits[-1] if hits else ""
