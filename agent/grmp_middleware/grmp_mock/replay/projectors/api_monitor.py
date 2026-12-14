"""管控 API 投影器:监控曲线与指标分组。曲线全部取 model/platform_metrics(采样网格、派生值、宕机无数据),
分组与单位取 model/platform_metric_table。

  api.tpops.monitor.metrics        POST /v3/monitor/metrics          TPOPS API 参考 §4.15.1「查询监控指标」
  api.tpops.monitor.metric_groups  GET  /v3/monitor/metrics/series   TPOPS API 参考 §4.15.2「查询监控指标分组」

监控曲线(响应示例的形态 A):
  - metric_infos 只有一项(本实例):instance_id、time_interval(默认时间间隔,platform_metrics.interval_for:
    时间窗 ≤ 1 小时 10 秒、≤ 6 小时 60 秒、更长 300 秒);
  - 每个请求的指标一条 metrics 项:node_id 是所查节点 ID 用逗号拼接(主节点在前),series 的键是节点的数据 IP、
    值数组与 timestamps 一一对应;collection_frequency 是该指标的采集周期(秒);
  - 采样点:该指标步长 = max(采集周期, 时间间隔),落在绝对时刻的整倍数上,只取 [start_time, min(end_time, 此刻)] 内的点,
    时间戳为毫秒;节点所在主机宕机的点为 null;
  - 指标名须是平台指标名(platform_metric_table.METRICS 里的,不认世界里告警用的短名);认不出或给了空列表回
    400 DBS.280001 [metric_names](响应示例);node_ids 不给 = 全部节点,认不出的节点回参数错误 [node_id],
    给了空列表回 [node_ids];
  - instance_id 不是本实例回 404 DBS.200002;start_time / end_time 必填,终点早于起点回参数错误 [end_time]。
指标分组:按请求的分组名(去重、保持请求顺序)各给一项 {name, metrics: [{name, unit}]},指标与单位照常量表;
认不出的分组名回响应示例里的 400 DBS.280270 The parameter does not exist.(文档错误码表没有中文说明,照示例原文)。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence

from ...api_platform import ApiPlatformError, param_error
from ..model import platform_metrics as pm
from ..model import platform_time as pt
from ..model.platform_ids import NodeIds
from ..model.platform_metric_table import BY_GROUP, METRICS
from . import _api_util as u

NO_GROUP = (400, "DBS.280270", "The parameter does not exist.")
NODE_JOIN = ","


def _metric_names(typed: Mapping[str, Any]) -> List[str]:
    names = typed.get("metric_names")
    if not names or not all(str(n) in METRICS for n in names):
        raise param_error("metric_names")
    return list(dict.fromkeys(str(n) for n in names))


def _metric_item(st, name: str, nodes: Sequence[NodeIds], a: float, b: float, interval: int) -> Dict[str, Any]:
    per_node = [(n, pm.series(st, n.node_name, name, a, b, interval)) for n in nodes]
    xs = [x for x, _ in per_node[0][1]] if per_node else []
    return {"name": name, "series": {n.data_ip: [v for _, v in pts] for n, pts in per_node},
            "timestamps": [pt.epoch_ms(st, x) for x in xs], "node_id": NODE_JOIN.join(n.node_id for n in nodes),
            "collection_frequency": METRICS[name].freq_s}


def monitor_metrics(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    names = _metric_names(typed)
    nodes = u.nodes_of(st, typed.get("node_ids"))
    a, b = u.window(st, typed, required=True)
    interval = pm.interval_for(b - a)
    metrics = [_metric_item(st, name, nodes, a, b, interval) for name in names]
    return {"metric_infos": [{"metrics": metrics, "instance_id": u.instance_id(st), "time_interval": interval}]}


def metric_groups(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    wanted = list(dict.fromkeys(str(g).strip().upper() for g in (typed.get("name") or [])))
    if not wanted or any(g not in BY_GROUP for g in wanted):
        raise ApiPlatformError(*NO_GROUP)
    return {"series": [{"name": g, "metrics": [{"name": m.name, "unit": m.unit} for m in BY_GROUP[g]]}
                       for g in wanted]}


API_PROJECTORS = {
    "api.tpops.monitor.metrics": monitor_metrics,
    "api.tpops.monitor.metric_groups": metric_groups,
}
