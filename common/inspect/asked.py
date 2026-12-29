"""触发原文点名的指标:取它在所问时段的读数(v1.7.9)。

应用侧是看到「某个时点某个指标异常」才触发巡检的,一句话里点了 CPU、内存、锁等待,结论就要先回答这几项当时是多少。
结构化告警有告警核实(alertcheck)去取;只有一句话时原先没有哪一路专门取,结论里也就没有数。这里补上:
  · 认指标用告警对照表(alert_metrics.METRICS),另加几个口语说法(「被锁了」);告警已经核实的那一项不重复取;
  · 平台监控曲线一次查齐(各指标的第一条平台指标),取所问时段内的最高值与时刻,TPS 这类过低才算异常的取最低值;
    有几个节点时取最突出的那个;
  · 库内此刻值(alert_probe)并列取一份。所问时段已经过去、曲线又没取到时写明「所问时段曲线未取到」,
    此刻值只能说明此刻;
  · 两边都没有的指标列进 missing,由编排记进「查不了的部分」。
"""
from __future__ import annotations

import dataclasses
import re
import statistics
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Mapping, Optional, Pattern, Sequence, Tuple

from . import alert_metrics as am
from . import alert_platform, alert_probe, metric_units
from . import facts as F

ROLE = "asked_check"           # 记进台账的事实都带这个标记:写作素材与压缩结论据此认出它们
MAX_METRICS = 4
LOOKBACK_MIN = 30              # 曲线从所问时段前多少分钟取起(此前的水平)
_TS = "%Y-%m-%d %H:%M:%S"
_LABELS: Mapping[str, str] = {
    "host_cpu": "主机 CPU", "db_cpu": "CPU", "memory": "内存", "disk": "磁盘使用率", "io": "IOPS",
    "active_sessions": "活跃会话", "lock_wait": "等锁会话", "deadlocks": "死锁", "connections": "连接",
    "tps": "TPS", "qps": "QPS", "repl_lag": "复制延迟", "slow_sql": "慢 SQL"}
# 平台曲线量的不是指标表上那个数的:慢 SQL 这一项平台给的是响应时间
_CURVE_LABELS: Mapping[str, str] = {"rds104_gaussv5_p95": "P95 响应时间", "rds096_gaussv5_resp_avg": "平均响应时间"}
_NOT_IO = re.compile(r"读写分[离流]")
_TIME_UNITS: Mapping[str, float] = {"us": 0.001, "μs": 0.001, "µs": 0.001, "微秒": 0.001, "ms": 1.0, "毫秒": 1.0}
# 告警名里不这么写、人说话时常用的说法
_SPOKEN: Mapping[str, Pattern[str]] = {"lock_wait": re.compile(r"被锁|锁(?:住|表|冲突|超时|堆积)|等待?锁")}


@dataclasses.dataclass(frozen=True)
class Checked:
    facts: Tuple[F.Fact, ...] = ()
    missing: Tuple[str, ...] = ()      # 平台与库内都没取到的指标(称呼)


def label(metric: am.AlertMetric) -> str:
    return _LABELS.get(metric.key, metric.label)


def curve_label(source: str) -> str:
    """平台曲线自己的称呼;与指标表同名的为空。"""
    return _CURVE_LABELS.get(str(source or "").lower(), "")


def _source_of(metric: am.AlertMetric) -> str:
    return metric.platform_metrics[0] if metric.platform_metrics else metric.key


def named(text: str, alert: Optional[Mapping[str, Any]] = None) -> Tuple[am.AlertMetric, ...]:
    """原文点名的指标,按说到的先后。同一条平台曲线的只留更具体的那项(「主机 CPU」不再另算「CPU」)。"""
    known = am.match(alert) if alert else None
    seen = {_source_of(known)} if known is not None else set()
    hits: List[Tuple[int, am.AlertMetric]] = []
    text = _NOT_IO.sub("", text or "")
    for metric in am.METRICS:
        spoken = _SPOKEN.get(metric.key)
        found = [m.start() for p in (metric.pattern, spoken) if p is not None for m in [p.search(text)] if m]
        if found and _source_of(metric) not in seen:
            seen.add(_source_of(metric))
            hits.append((min(found), metric))
    return tuple(m for _at, m in sorted(hits, key=lambda h: h[0]))[:MAX_METRICS]


def _curves(metrics: Sequence[am.AlertMetric], mgmt: Any, now: str, begin: str, end: str) -> Dict[str, F.Fact]:
    """指标 key → 平台曲线事实。没有管控会话、没问时段、平台没取到(覆盖账本另有记录)都为空。"""
    wanted = {_source_of(m): m for m in metrics if m.platform_metrics}
    if mgmt is None or not wanted or not begin:
        return {}
    stop = end or now
    start = (datetime.strptime(begin, _TS) - timedelta(minutes=LOOKBACK_MIN)).strftime(_TS)
    res = alert_platform.metric_series(mgmt, start, stop, metrics=list(wanted))
    if not res.ok:
        return {}
    units = metric_units.platform_units(mgmt)
    best: Dict[str, F.Fact] = {}
    for name, metric in wanted.items():
        rows = [r for r in res.rows if str(r.get("metric") or "").lower() == name.lower()]
        fact = _peak_fact(metric, res.api, rows, metric_units.unit_of(name, units), now, begin, stop)
        if fact is not None:
            best[metric.key] = fact
    return best


def _peak_fact(metric: am.AlertMetric, api: str, rows: Sequence[Mapping[str, Any]], unit: str, now: str, begin: str,
               stop: str) -> Optional[F.Fact]:
    """所问时段内最突出的一个点(各节点里取最突出的);时段内没有点返回 None。"""
    low = metric.direction == am.LOW
    points = [(float(r["value"]), str(r["time"]), str(r["node_id"])) for r in rows
              if r.get("value") is not None and r.get("time") and r.get("node_id")]
    inside = [p for p in points if begin <= p[1] <= stop]
    if not inside:
        return None
    value, at, node = (min if low else max)(inside, key=lambda p: p[0])
    before = [v for v, t, n in points if n == node and t < begin]
    base = round(statistics.median(before), 2) if before else None
    word, name = "最低" if low else "最高", curve_label(_source_of(metric)) or label(metric)
    text = "原文点名的%s：平台监控 %s 节点 %s 在 %s 到 %s %s %s（%s）%s" % (
        name, _source_of(metric), node, begin, stop, word, show(value, unit), at,
        "，此前约 %s" % show(base, unit) if base is not None else "")
    return F.Fact("api:" + api, text, F.SLOT_PHENOMENON, at=at,
                  values={"role": ROLE, "key": metric.key, "label": name, "unit": unit, "low": low,
                          "peak": value, "peak_at": at, "base": base, "node": node, "begin": begin, "end": stop,
                          "asked_at": now})


def _now_fact(metric: am.AlertMetric, probe: alert_probe.Probe, now: str, begin: str, end: str) -> F.Fact:
    value = probe.pct if probe.pct is not None else probe.value
    unit = "%" if probe.pct is not None else probe.unit
    return F.Fact("sql:" + probe.script, probe.text, F.SLOT_PHENOMENON, at=now,
                  values={"role": ROLE, "key": metric.key, "label": label(metric), "unit": unit, "now": value,
                          "probe": probe.key, "begin": begin, "end": end, "asked_at": now})


def check(metrics: Sequence[am.AlertMetric], runner: Any, mgmt: Any, db_now: str, begin: str = "", end: str = "", *,
          sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> Checked:
    """取这几项的读数。begin/end 是所问时段(库钟;没问时段为空),db_now 是数据库此刻。"""
    keys = [m.db_probe for m in metrics if m.db_probe]
    probes = alert_probe.take(runner, keys, db_now, sleep=sleep, clock=clock) if keys else {}
    curves = _curves(metrics, mgmt, db_now, begin, end)
    facts: List[F.Fact] = []
    missing: List[str] = []
    for metric in metrics:
        probe = probes.get(metric.db_probe) if metric.db_probe else None
        got = [curves[metric.key]] if metric.key in curves else []
        if probe is not None and probe.ok:
            got.append(_now_fact(metric, probe, db_now, begin, end))
        facts += got
        if not got:
            missing.append(label(metric))
    return Checked(tuple(facts), tuple(missing))


def show(value: Optional[float], unit: str) -> str:
    """读数的写法:「93.4%」「3 个」「1.5 GB」(字节按 1024 进位)「850 毫秒」;没有单位只写数。"""
    if value is None:
        return "未知"
    if unit.lower() in _TIME_UNITS:
        ms = value * _TIME_UNITS[unit.lower()]
        return "%s 秒" % _num(ms / 1000) if ms >= 10000 else "%s 毫秒" % _num(ms)
    if unit == "字节":
        for name in ("B", "KB", "MB", "GB"):
            if value < 1024:
                return "%s %s" % (_num(value), name)
            value /= 1024
        return "%s TB" % _num(value)
    return _num(value) + (unit if unit == "%" else " " + unit if unit else "")


def _num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else ("%.1f" % value)


def _join(head: str, tail: str) -> str:
    """中英文之间空一格,中文之间不空。"""
    ascii_edge = bool(head) and bool(tail) and (head[-1].isascii() or tail[0].isascii())
    return head + (" " if ascii_edge else "") + tail


def span(begin: str, end: str, asked_at: str = "") -> str:
    """所问时段的短写法「10:05–10:25」;不是今天的带上月日。"""
    day = "" if not asked_at or begin[:10] == asked_at[:10] else begin[5:10] + " "
    return "%s%s–%s" % (day, begin[11:16], end[11:16])


def phrase(values: Sequence[Mapping[str, Any]], brief: bool = False) -> str:
    """几条事实的 values → 一句「10:05–10:25 最高 CPU 93.4%、内存 71%」;没有返回空串。brief:起止时刻写成「所问时段」。"""
    high: List[str] = []
    low: List[str] = []
    now: List[Tuple[str, str]] = []
    window = ""
    done = {str(v.get("key")) for v in values if v.get("peak") is not None}
    for v in values:
        name, unit = str(v.get("label") or ""), str(v.get("unit") or "")
        if v.get("peak") is not None:
            window = window or ("所问时段" if brief else span(str(v["begin"]), str(v["end"]), str(v.get("asked_at") or "")))
            if v.get("low"):
                low.append(_join(name, "最低 " + show(v["peak"], unit)))
            else:
                high.append(_join(name, show(v["peak"], unit)))
        elif v.get("now") is not None and str(v.get("key")) not in done:
            now.append((name, show(v["now"], unit)))
    parts = [_join("最高", "、".join(high))] if high else []
    parts += ["、".join(low)] if low else []
    out = [_join(window, "，".join(parts)) if brief else window + " " + "，".join(parts)] if parts else []
    if now and any(v.get("begin") for v in values):
        out.append("、".join(_join(name, "此刻 " + val) for name, val in now) + "，所问时段曲线未取到")
    elif now:
        out.append(_join("此刻", "、".join(_join(name, val) for name, val in now)))
    return "；".join(out)
