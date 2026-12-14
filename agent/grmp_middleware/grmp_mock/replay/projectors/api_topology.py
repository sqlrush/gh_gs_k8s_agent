"""管控 API 投影器:实例拓扑。组件列表与主备平衡,数据全部取 model/platform_nodes(components、balanced、node_view)。

  api.gaussdb.instance.components   GET /gaussdb/v3/{project_id}/instances/{id}/components   GaussDB API 参考「查询实例的组件列表」
  api.tpops.instance.components     GET /gaussdb/v3/instances/{id}/components                TPOPS API 参考 §4.11.3
  api.gaussdb.instance.ha_balance   GET /gaussdb/v3/{project_id}/instances/{id}/balance      GaussDB API 参考「查询实例主备平衡状态」

口径:
  - 每个节点上 CM、ETCD、DN 各一个(集中式实例响应示例的写法);组件状态照 platform_nodes.components:
    CM Primary / Standby、ETCD StateLeader / StateFollower、DN Primary / Standby(详情 Normal);
    主机宕机(fault)的节点组件全 Down,主机 abnormal 的节点 DN Down、详情 Disconnected;
  - 节点 id / name 与实例列表一致(节点 ID、节点名 dn_6001 …);availability_zone_id 与 description 都写可用区 az1 / az2
    (异地机房的异步备在 az2);节点状态:主机正常为 normal,否则 abnormal(假设:文档没列取值);
  - 组件的 role 是所在节点的类型 master / slave(GaussDB 集中式示例的写法);
  - GaussDB 照其示例:distributed_id 非 DN 为空串、DN 为 "60011",detail 非 DN 为空串;total_count 是节点数(示例 3 个节点
    9 个组件,total_count 为 3);
  - TPOPS 照其示例:节点多 hostname;distributed_id 非 DN 为 null、DN 为整数 60011,detail 非 DN 为 null;
    顶层取示例的对象形态 {nodes, total_count}(文档响应表写的是顶层数组,登记说明里已写明两种都认,适配层两种都收);
    total_count 照 TPOPS 字段表写的「组件数」;
  - 过滤:component_type(DN / CM / ETCD,不分大小写,ALL 或不给 = 全部)只留该类组件,没有该类组件的节点不列;
    CN / GTM 是合法取值但集中式实例没有,回空;别的取值回参数错误 [component_type];
    availability_zone_id(ALL 或不给 = 全部);TPOPS 另有 node_name、node_id、hostname(相等匹配);
  - 分页按节点:offset 从 0 起,limit 默认 100(1–100);
  - 主备平衡:主库落在编号最小的 DN 上为平衡(platform_nodes.balanced),主备切换后为 false。
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Mapping, Optional

from ...api_platform import param_error
from ..model import platform_nodes as pn
from . import _api_util as u

NODE_NORMAL, NODE_ABNORMAL = "normal", "abnormal"
ALL = "ALL"
KINDS = ("CM", "ETCD", "DN")
ABSENT_KINDS = ("CN", "GTM")                  # 分布式才有;集中式实例按合法取值回空
DN = "DN"
PAGE_DEFAULT = 100
PAGE_MAX = 100
TPOPS_NODE_FILTERS = (("node_name", "name"), ("node_id", "id"), ("hostname", "hostname"))


def _kind_filter(typed: Mapping[str, Any]) -> Optional[str]:
    raw = typed.get("component_type")
    if raw in (None, "") or str(raw).upper() == ALL:
        return None
    kind = str(raw).upper()
    if kind not in KINDS + ABSENT_KINDS:
        raise param_error("component_type")
    return kind


def _az_filter(typed: Mapping[str, Any]) -> Optional[str]:
    raw = typed.get("availability_zone_id")
    return None if raw in (None, "") or str(raw).upper() == ALL else str(raw)


def _gaussdb_component(c: pn.Component) -> Dict[str, Any]:
    dn = c.kind == DN
    return {"id": c.name, "role": c.role, "status": c.status, "distributed_id": c.distributed_id if dn else "",
            "type": c.kind, "detail": c.detail if dn else ""}


def _tpops_component(c: pn.Component) -> Dict[str, Any]:
    dn = c.kind == DN
    return {"id": c.name, "role": c.role, "status": c.status,
            "distributed_id": int(c.distributed_id) if dn and c.distributed_id else None,
            "type": c.kind, "detail": c.detail if dn else None}


def _node_item(v: pn.NodeView, comps: List[Dict[str, Any]], tpops: bool) -> Dict[str, Any]:
    name = v.ids.shown(pn.TPOPS if tpops else pn.GAUSSDB)
    out: Dict[str, Any] = {"components": comps, "id": v.ids.node_id, "name": name}
    if tpops:
        out["hostname"] = v.ids.hostname
    out.update({"availability_zone_id": v.az, "description": v.az,
                "status": NODE_NORMAL if v.healthy else NODE_ABNORMAL})
    return out


def _nodes(st, typed: Mapping[str, Any], tpops: bool) -> List[Dict[str, Any]]:
    """过滤后的节点(主节点在前),每个节点带它的组件。"""
    kind, az = _kind_filter(typed), _az_filter(typed)
    shape: Callable[[pn.Component], Dict[str, Any]] = _tpops_component if tpops else _gaussdb_component
    comps = pn.components(st, st.t)
    out = []
    for v in pn.nodes(st, st.t):
        mine = [shape(c) for c in comps if c.node.name == v.name and (kind is None or c.kind == kind)]
        if mine and (az is None or v.az == az):
            out.append(_node_item(v, mine, tpops))
    return out


def _tpops_match(item: Mapping[str, Any], typed: Mapping[str, Any]) -> bool:
    return all(typed.get(key) in (None, "") or str(typed[key]) == item[field] for key, field in TPOPS_NODE_FILTERS)


def gaussdb_components(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    nodes = _nodes(st, typed, tpops=False)
    return {"nodes": u.page(nodes, typed, PAGE_DEFAULT, PAGE_MAX), "total_count": len(nodes)}


def tpops_components(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    nodes = [n for n in _nodes(st, typed, tpops=True) if _tpops_match(n, typed)]
    return {"nodes": u.page(nodes, typed, PAGE_DEFAULT, PAGE_MAX),
            "total_count": sum(len(n["components"]) for n in nodes)}


def ha_balance(st, typed: Mapping[str, Any], request) -> Dict[str, bool]:
    u.check_instance(st, typed.get("instance_id"))
    return {"balanced": pn.balanced(st, st.t)}


API_PROJECTORS = {
    "api.gaussdb.instance.components": gaussdb_components,
    "api.tpops.instance.components": tpops_components,
    "api.gaussdb.instance.ha_balance": ha_balance,
}
