"""监控曲线:拐点定位与「主机口径 ↔ 库内口径」对照的库外一半(巡检镜像设计 §3.4、§3.5、§3.7 第 6 条)。

平台返回的形状(TPOPS API 参考 §4.15.1 响应示例):每个指标一条,node_id 是所查节点 ID 用逗号拼起来的串,
series 的键是**节点的数据 IP**、值是与 timestamps 一一对应的数组。所以主备角色要按 IP 对到节点,不能按 node_id。
这里拆成一点一行,和库内分钟序列(diag.asp_*_series)同一口径:时间是数据库时钟、值是数值,拐点算法两边共用。
series 的键不是本实例节点 IP 时(个别版本给维度名),键名放进 dimension;node_id 只列了一个节点就归给它,
否则不猜归属(node_id 为空),note 里点出来。
"""
from __future__ import annotations

import dataclasses
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..grmp.errors import BAD_PARAMS
from . import apis, clock as _clock, flatten, instance
from .result import MgmtResult
from .session import MgmtSession

DEFAULT_HOURS = 1
NODE_JOIN = ","                  # 响应里 node_id 把几个节点 ID 用逗号拼在一起(文档 node_id 字段说明)
_IP_LIKE = re.compile(r"^(\d{1,3}(\.\d{1,3}){3}|[0-9A-Fa-f:]*:[0-9A-Fa-f:.]*)$")   # IPv4 / IPv6 写法(含掩去末段的不算)
# 文档列出的全部分组(查询监控指标分组的 name 取值)
GROUPS = ("CPUMEMORY", "CONNECTION", "SYNCSTAT", "PROCESSRESOURCE", "NETWORK", "TRANSACTION", "IOSTORAGE",
          "LOCK", "INSTATUS", "FORDR", "AGENTSTATUS")


def metric_groups(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, *,
                  groups: Sequence[str] = GROUPS, **kw: Any) -> MgmtResult:
    """可用的监控指标名、所属分组和单位(api.tpops.monitor.metric_groups,只有 TPOPS 有)。metric_series 的前置:
    指标名以它为准,不凭记忆写。start / end 不用。

    rows 一个指标一行:group(分组名)、metric(指标名,传给 metric_series 的就是它)、unit(平台给的单位原文)。"""
    api = apis.T_METRIC_GROUPS
    if not s.pick(api):
        return s.not_enabled(api)
    res = s.fetch(api, {"name": list(groups)})
    if not res.ok:
        return s.settle(res)
    rows = [{"group": g.get("name"), "metric": m.get("name"), "unit": m.get("unit")}
            for g in flatten.records(res.raw, "series") for m in flatten.records(g, "metrics")]
    return s.finish(res, rows)


def _series_items(series: Any) -> List[tuple]:
    """series 一般是 {维度: [值…]};个别版本直接给数组,当作无名维度。"""
    if isinstance(series, Mapping):
        return [(str(k), v) for k, v in series.items() if isinstance(v, list)]
    if isinstance(series, list):
        return [("", series)]
    return []


@dataclasses.dataclass(frozen=True)
class _Nodes:
    """本实例节点的两种索引:数据 IP → 节点、节点 id → 角色。"""

    by_ip: Mapping[str, instance.Node]
    roles: Mapping[str, str]

    @staticmethod
    def of(info: instance.InstanceInfo) -> "_Nodes":
        return _Nodes(by_ip={ip: n for n in info.nodes for ip in (n.ips or ((n.ip,) if n.ip else ()))},
                      roles={n.id: n.role for n in info.nodes})


def _owner(key: str, listed: Sequence[str], nodes: _Nodes) -> Tuple[Optional[str], Optional[str], Optional[str],
                                                                   Optional[str]]:
    """series 的一个键 → (node_id, node_role, node_ip, dimension)。"""
    if key in nodes.by_ip:
        node = nodes.by_ip[key]
        return node.id or None, node.role or None, key, None
    ip = key if _IP_LIKE.match(key) else None
    dim = None if ip else (key or None)
    if len(listed) == 1:
        return listed[0], nodes.roles.get(listed[0]) or None, ip, dim
    return None, None, ip, dim


def _points(s: MgmtSession, metric: Mapping[str, Any], nodes: _Nodes) -> Tuple[List[Dict[str, Any]], List[str]]:
    """一条指标 → 一点一行;同时交回归不到节点的 series 键(写进 note)。"""
    stamps = metric.get("timestamps") if isinstance(metric.get("timestamps"), list) else []
    times = [_clock.to_db(t, s.clock, seconds=True) for t in stamps]
    listed = [x.strip() for x in str(metric.get("node_id") or "").split(NODE_JOIN) if x.strip()]
    rows: List[Dict[str, Any]] = []
    stray: List[str] = []
    for key, values in _series_items(metric.get("series")):
        node_id, role, ip, dim = _owner(key, listed, nodes)
        if node_id is None:
            stray.append(key)
        base = {"metric": metric.get("name"), "node_id": node_id, "node_role": role, "node_ip": ip,
                "interval_s": flatten.num(metric.get("collection_frequency")), "dimension": dim}
        rows.extend({**base, "time": at, "value": flatten.num(v)} for at, v in zip(times, values) if at is not None)
    return rows, stray


def metric_series(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, *,
                  metrics: Sequence[str] = (), node: Optional[str] = None, **kw: Any) -> MgmtResult:
    """指定指标在时间窗内的曲线(api.tpops.monitor.metrics,只有 TPOPS 有)。

    metrics:指标名列表(必填,取自 metric_groups);node:不给查本实例全部节点,'primary' / 'standby' 按角色,
    也可给节点 id / 节点名 / 节点 IP。缺省时间窗:最近 DEFAULT_HOURS 小时;超过登记的 max_window_hours 截成最近的上限窗口。
    rows 一个点一行(按指标、节点、维度、时间排好):metric、node_id、node_role(primary / standby;按 series 的数据 IP
    对到节点)、node_ip、interval_s(平台的采集周期,秒)、dimension(series 的键不是节点 IP 时才有,否则为空)、
    time(数据库时钟)、value(数值;单位见 metric_groups 的 unit;节点宕机时段平台给 null,这里为 None)。
    时间戳认 13 位毫秒,也认 10 位秒。"""
    api, info, fail = instance.target(s, apis.T_METRICS)
    if fail is not None:
        return fail
    names = [str(m) for m in (metrics or ()) if str(m).strip()]
    if not names:
        return s.fail(api, BAD_PARAMS, "参数不合法:没给指标名(metrics),先用 metric_groups 查可用指标")
    node_ids = info.node_ids(node) if node else ()
    if node and not node_ids:
        return s.fail(api, BAD_PARAMS, "参数不合法:本实例里没有节点 %s" % node)
    win, bad = s.window_or_fail(api, start, end, DEFAULT_HOURS)
    if bad is not None:
        return bad
    res = s.fetch(api, {"instance_id": info.instance_id, "node_ids": list(node_ids) or None, "metric_names": names,
                        "start_time": _clock.db_to_ms(win.start, s.clock),
                        "end_time": _clock.db_to_ms(win.end, s.clock)})
    if not res.ok:
        return s.settle(res)
    nodes = _Nodes.of(info)
    parts = [_points(s, m, nodes) for block in flatten.records(res.raw, "metric_infos")
             for m in flatten.records(block, "metrics")]
    rows = sorted((p for pts, _ in parts for p in pts),
                  key=lambda r: (str(r["metric"]), str(r["node_id"]), str(r["dimension"]), r["time"]))
    stray = sorted({k for _, keys in parts for k in keys})
    note = _join(win.note, "" if rows else "平台在这段时间没有这些指标的数据",
                 "series 的键 %s 对不上本实例节点的 IP,这些点没归到节点" % "、".join(stray) if stray else "")
    return s.finish(res, rows, note)


def _join(*notes: str) -> str:
    return ";".join(n for n in notes if n)
