"""拐点定位的平台侧序列(v1.7.0 巡检):管控平台监控曲线(TPOPS 查询监控指标)按节点拆成序列。

**为什么要平台这一半。** 库内序列看到的是「库里的会话与语句」,主机 CPU、内存、磁盘、IO 的起伏只有平台曲线有;
两边各自定一个拐点再对照:对得上,起点就确认了;对不上,两个时刻都写出来,并说明各自依据 —— 常见的是
主机上别的进程先吃满资源、库内滞后才堆起会话,这本身就是线索。

看哪些指标:默认 CPU / 内存 / 磁盘 / IO / 连接数;focus 给了告警指标(alert_metrics 的 key)或画像主题时,
把对应的指标排在前面并补上。指标名按《TPOPS API 参考》附录 A.4 的监控指标项,登记在 alert_metrics.py。
时间由适配层换成数据库时钟(common/mgmt),这里不再换算。
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..mgmt import metric_series
from ..mgmt.result import MgmtResult
from ..triage import switches as tsw
from . import alert_metrics, metric_units
from .onset_series import Series

# 不给 focus 时看的平台指标:主机 CPU、内存、磁盘使用率、IOPS、在线会话
DEFAULT_METRICS: Tuple[str, ...] = (
    "sys001_cpu_usage", "sys010_mem_usage", "sys065_disk_usage", "sys069_iops", "rds143_gaussv5_online_session",
)
# 画像主题 → 平台指标(主题来自 common/triage/switches.py)
TOPIC_METRICS: Mapping[str, Tuple[str, ...]] = {
    tsw.TOPIC_CPU: ("sys001_cpu_usage",),
    tsw.TOPIC_SLOW: ("rds104_gaussv5_P95", "rds096_gaussv5_resp_avg"),
    tsw.TOPIC_CONN: ("rds143_gaussv5_online_session", "rds117_gaussv5_active_session"),
    tsw.TOPIC_STATS: (),
    tsw.TOPIC_IO: ("sys069_iops", "cpu_wait_usage"),
    tsw.TOPIC_REPLICATION: ("rds083_gaussv5_standby_delay",),
    tsw.TOPIC_LOCK: ("rds195_gaussv5_locks_session",),
    tsw.TOPIC_MEMORY: ("sys010_mem_usage", "rds111_process_used_memory_usage"),
}
MAX_METRICS = 8          # 一次最多查几个指标:平台按指标 × 节点回曲线,太多会撞登记的超时
FLOOR_PCT = 5.0          # 百分比类指标峰值不到 5% 时不算发作(空闲机器上的 1% → 3% 不是异常)


def metrics_for(focus: Sequence[str]) -> Tuple[str, ...]:
    """focus(告警指标 key 或画像主题)→ 要查的平台指标,focus 的排前面,默认的补在后面。认不出的 focus 抛错。"""
    picked: List[str] = []
    # 画像主题常是集合(无序):排一下序,同样的 focus 每次查同样的指标
    ordered = list(focus) if isinstance(focus, (list, tuple)) else sorted(focus or ())
    for item in ordered:
        key = str(item).strip()
        if key in alert_metrics.BY_KEY:
            picked.extend(alert_metrics.BY_KEY[key].platform_metrics)
        elif key in TOPIC_METRICS:
            picked.extend(TOPIC_METRICS[key])
        else:
            raise ValueError("拐点定位的 focus 认不出:%r(可用:告警指标 %s;画像主题 %s)"
                             % (key, "、".join(alert_metrics.BY_KEY), "、".join(sorted(TOPIC_METRICS))))
    picked.extend(DEFAULT_METRICS)
    return tuple(dict.fromkeys(picked))[:MAX_METRICS]


def fetch(mgmt: Any, start: str, end: str, metrics: Sequence[str]) -> Optional[MgmtResult]:
    """查平台曲线。没有管控会话(mgmt 为 None)返回 None;其余一律回 MgmtResult(失败写在 status / note)。"""
    if mgmt is None:
        return None
    return metric_series(mgmt, start, end, metrics=list(metrics))


def series_of(res: Optional[MgmtResult], units: Optional[Mapping[str, str]] = None) -> Tuple[Series, ...]:
    """平台曲线 → 每个(指标, 节点, 维度)一条序列,带读数单位(metric_units)。取数失败或没有点时为空。"""
    if res is None or not res.ok:
        return ()
    groups: Dict[Tuple[str, str, str, str], List[Tuple[str, float]]] = defaultdict(list)
    for r in _usable(res.rows):
        value = r["value"]
        # 带上 node_ip:单节点实例上 IP 认不出的几条键都归给那个节点、dimension 为空,只能靠 IP 分开
        key = (str(r.get("metric") or ""), str(r["node_id"]), str(r.get("dimension") or ""), str(r.get("node_ip") or ""))
        groups[key].append((str(r["time"]), float(value)))
    out = []
    for (metric, node, dim, _ip), pts in sorted(groups.items()):
        label = metric + ("(%s)" % dim if dim else "")
        floor = FLOOR_PCT if "usage" in metric or "ratio" in metric else 0.0
        out.append(Series(metric, label, res.api, metric_units.unit_of(metric, units), tuple(sorted(pts)), floor, node))
    return tuple(out)


def interval_of(res: Optional[MgmtResult]) -> float:
    """平台的采集周期(秒),取各点里最大的那个;没有就当 60 秒。对照两侧拐点时按它放宽容差。"""
    if res is None or not res.ok:
        return 0.0
    vals = [float(r.get("interval_s")) for r in res.rows if isinstance(r.get("interval_s"), (int, float))]
    return max(vals) if vals else 60.0


def unavailable_note(res: Optional[MgmtResult]) -> str:
    """平台这一半为什么没有:没有管控会话 / 未开通 / 平台报错…… 原话写进 basis。"""
    if res is None:
        return "平台侧未开通(本次没有管控 API 会话),只按库内序列定拐点"
    if not res.ok:
        return "平台监控曲线(%s)没取到:%s,只按库内序列定拐点" % (res.api, res.note or res.status)
    if not res.rows:
        return "平台监控曲线在这段时间没有数据,只按库内序列定拐点"
    if not _usable(res.rows):
        return "平台监控曲线的点都没归到本实例节点(%s),只按库内序列定拐点" % (res.note or "series 的键对不上节点 IP")
    return ""


def _usable(rows: Sequence[Mapping[str, Any]]) -> Tuple[Mapping[str, Any], ...]:
    """能用来定拐点的点:有值、有时刻、归到了节点。
    为什么丢掉 node_id 为空的点:适配层按数据 IP 把点归到节点,对不上 IP、又有多个候选节点时不猜归属(note 里写明);
    这种点分不清是主机还是备机,混进按节点的序列会把别的节点的起伏算到这里。宕机时段 value 为 None,同样不算。"""
    return tuple(r for r in rows if r.get("value") is not None and r.get("time") and r.get("node_id"))
