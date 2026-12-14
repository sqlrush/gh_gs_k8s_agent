"""平台监控曲线:按指标名、节点、时间窗取采样点。派生规则见 platform_host_metrics / platform_db_metrics。

采样:
  - 采样点落在绝对时刻的整倍数上(采集周期 10 / 60 / 300 秒,model/platform_metric_table.py),只取不晚于此刻的点;
  - 请求时间窗 ≤ 1 小时按 10 秒的间隔给点,≤ 6 小时 60 秒,更长 300 秒;每个指标实际步长 = max(采集周期, 间隔);
  - 节点所在主机宕机(platform.hosts 为 fault)的时段没有数据(该点为 None);实例启动之前没有库内数据;
  - 数值保留两位小数(计数类为整数);同一世界、同一点处处相同(按 (实例, 指标, 时刻) 缓存)。
告警数值对曲线:value_at(…, 告警 first) 取 first 及以前最近的一个采样点。
"""
from __future__ import annotations

import math
from typing import List, Optional, Tuple

from . import platform_time
from .platform_db_metrics import DB_FNS
from .platform_host_metrics import HOST_FNS, Ctx
from .platform_metric_table import METRICS, MetricDef, resolve
from .platform_nodes import memo, node_state, node_view

INTERVALS = ((3600.0, 10), (6 * 3600.0, 60))
LONG_INTERVAL = 300
COUNT_UNITS = ("Count",)
FNS = {**HOST_FNS, **DB_FNS}


def interval_for(window_s: float) -> int:
    """时间窗 → 默认时间间隔(秒)。"""
    for limit, step in INTERVALS:
        if window_s <= limit:
            return step
    return LONG_INTERVAL


def _round(value: Optional[float], unit: str) -> Optional[float]:
    if value is None or not math.isfinite(value):
        return None
    if unit in COUNT_UNITS and float(value).is_integer():
        return float(int(value))
    return round(float(value), 2)


def _sample(st, node: str, mdef: MetricDef, x: float) -> Optional[float]:
    view = node_view(st, node, x)
    if not view.up:
        return None
    ns = node_state(st, node)
    if x < ns.instance_start and mdef.group not in ("CPUMEMORY", "IOSTORAGE", "NETWORK"):
        return None
    fn = FNS.get(mdef.name)
    if fn is None:
        return None
    return _round(fn(Ctx(ns, view, x, float(mdef.freq_s))), mdef.unit)


def sample(st, node: str, metric: str, x: float) -> Optional[float]:
    """某节点某指标在采样点 x 的值(x 应在采样网格上;不在也照算)。认不出的指标返回 None。"""
    name = resolve(metric)
    if not name:
        return None
    mdef = METRICS[name]
    return memo(st.model, ("plat-metric", node, name, x), lambda: _sample(st, node, mdef, x))


def step_for(metric: str, interval: float) -> float:
    mdef = METRICS[resolve(metric)]
    return float(max(mdef.freq_s, int(interval)))


def series(st, node: str, metric: str, a: float, b: float, interval: float) -> List[Tuple[float, Optional[float]]]:
    """[a, min(b, 此刻)] 内的采样点 [(场景时刻, 值)]。"""
    if not resolve(metric):
        return []
    hi = min(b, st.t)
    return [(x, sample(st, node, metric, x)) for x in platform_time.grid(st, a, hi, step_for(metric, interval))]


def last_point(st, node: str, metric: str, t: float) -> Optional[float]:
    """t 及以前最近的采样点时刻(按指标采集周期)。"""
    name = resolve(metric)
    if not name:
        return None
    step = float(METRICS[name].freq_s)
    pts = platform_time.grid(st, t - step, t, step)
    return pts[-1] if pts else None


def value_at(st, node: str, metric: str, t: float) -> Optional[float]:
    """t 及以前最近一个采样点的值(告警数值、实时值用)。"""
    x = last_point(st, node, metric, t)
    return None if x is None else sample(st, node, metric, x)


def known(metric: str) -> bool:
    return bool(resolve(metric))
