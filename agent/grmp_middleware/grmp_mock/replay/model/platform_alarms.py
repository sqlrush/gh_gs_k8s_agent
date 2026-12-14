"""平台告警:剧本 platform.alarms(统一环境给几条早已清除的历史告警)→ 某时刻平台上看得到的告警记录。

  - first 之前看不到;cleared 及以后状态为 recovered(剧本写 status: cleared 则为 cleared),之前为 activated;
  - 最新告警时间:活动告警按指标采集周期持续刷新(t 及以前最近一个采样点,剧本写了 last 的不晚于 last);
    已恢复的取 last,没写取恢复前最后一个采样点;
  - 告警数值:剧本写了 value 以剧本为准;只写了 metric 的取派生曲线在 first 时刻(及以前最近一个采样点)的值;
    事件型告警(没写 metric)没有数值;
  - 告警 ID 是 7 位数字串(平台响应示例的写法),由世界种子与告警名、首次时刻确定;
  - 描述:剧本写了用剧本;指标告警按「<名称>:当前值 <值><单位>,阈值 <阈值><单位>」生成(计数类不带单位)。
告警与节点:node 写了节点名的挂在那个节点上;不写的是实例级告警(节点 ID 为空)。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from . import platform_metrics
from .platform_ids import hex32
from .platform_metric_table import METRICS, resolve
from .platform_nodes import ids, primary_name, spec
from .platform_spec import AlarmSpec

ACTIVATED, RECOVERED, CLEARED = "activated", "recovered", "cleared"
SEVERITY_ORDER = ("notice", "minor", "major", "critical")
ALARM_ID_DIGITS = 7
DEFAULT_CATEGORY = {"metric": "性能监控", "event": "实例状态"}


@dataclass(frozen=True)
class Alarm:
    alarm_id: str
    spec: AlarmSpec
    metric: str               # 平台指标名(事件型为空)
    value: Optional[float]
    status: str               # activated / recovered / cleared(t 时刻)
    first: float
    last: float
    cleared: Optional[float]

    @property
    def active(self) -> bool:
        return self.status == ACTIVATED

    @property
    def node(self) -> str:
        return self.spec.node

    @property
    def unit(self) -> str:
        return METRICS[self.metric].unit if self.metric else ""

    @property
    def unit_text(self) -> str:
        """描述里跟在数值后面的单位:% 紧跟,计数类不写,其余空一格。"""
        unit = self.unit
        if unit in ("", "Count"):
            return ""
        return unit if unit == "%" else " " + unit

    @property
    def category(self) -> str:
        return self.spec.category or DEFAULT_CATEGORY.get(self.spec.type.split("-")[-1], "实例状态")

    @property
    def description(self) -> str:
        if self.spec.description:
            return self.spec.description
        if self.value is None:
            return self.spec.name
        text = "%s:当前值 %s%s" % (self.spec.name, _num(self.value), self.unit_text)
        if self.spec.threshold is not None:
            text += ",阈值 %s%s" % (_num(self.spec.threshold), self.unit_text)
        return text


def _num(value: float) -> str:
    return ("%d" % value) if float(value).is_integer() else ("%.2f" % value).rstrip("0").rstrip(".")


def alarm_id(st, a: AlarmSpec) -> str:
    if a.key:
        return a.key
    digest = int(hex32("alarm", ids(st).seed, a.name, round(a.first, 3), a.node), 16)
    return str(10 ** (ALARM_ID_DIGITS - 1) + digest % (9 * 10 ** (ALARM_ID_DIGITS - 1)))


def curve_node(st, a: AlarmSpec) -> str:
    """告警数值对哪条曲线:写了节点按节点,实例级告警按主节点。"""
    return a.node or primary_name(st)


def derived_value(st, a: AlarmSpec) -> Optional[float]:
    """派生曲线在 first 时刻(及以前最近一个采样点)的值;认不出指标返回 None。"""
    if not a.metric or not resolve(a.metric):
        return None
    return platform_metrics.value_at(st, curve_node(st, a), a.metric, a.first)


def _last(st, a: AlarmSpec, metric: str, t: float, active: bool) -> float:
    upto = t if active else (a.cleared if a.cleared is not None else t)
    if a.last is not None:
        upto = min(upto, a.last)
    elif not active:
        upto = upto - 1.0
    point = platform_metrics.last_point(st, curve_node(st, a), metric or "sys001_cpu_usage", upto)
    return max(a.first, point if point is not None else a.first)


def alarm_at(st, a: AlarmSpec, t: float) -> Optional[Alarm]:
    if a.first > t:
        return None
    active = a.cleared is None or a.cleared > t
    status = ACTIVATED if active else (CLEARED if a.status == "cleared" else RECOVERED)
    metric = resolve(a.metric) if a.metric else ""
    value = a.value if a.value is not None else derived_value(st, a)
    return Alarm(alarm_id(st, a), a, metric, value, status, a.first, _last(st, a, metric, t, active),
                 None if active else a.cleared)


def alarms_at(st, t: float) -> List[Alarm]:
    """t 时刻平台上的全部告警(新的在前)。"""
    out = [x for x in (alarm_at(st, a, t) for a in spec(st).alarms) if x is not None]
    return sorted(out, key=lambda x: (-x.first, x.alarm_id))


def active_alarms(st, t: float) -> List[Alarm]:
    return [a for a in alarms_at(st, t) if a.active]
