"""管控 API 投影器:实例。两个实例列表,以及实例的扩展信息、高级特性。组件与主备平衡见 api_topology.py。

  api.gaussdb.instance.list         GET /gaussdb/v3.3/{project_id}/instances      GaussDB API 参考 24.7.30.10 §4.3.4
  api.tpops.instance.list           GET /gaussdb/v3.2/instances                   TPOPS API 参考 24.7.30.10 §4.11.9
  api.gaussdb.instance.extend_info  GET /gaussdb/v3/{project_id}/instances/{id}/extend-info?key=   GaussDB API 参考
  api.tpops.instance.extend_info    GET /gaussdb/v3/instances/{id}/extend-info?key=                TPOPS §4.11.2
  api.tpops.instance.features       GET /gaussdb/v3/instances/{id}/advance-features                TPOPS API 参考

实例列表的字段照 hw-api-catalog/out/catalog.yaml 的 response_fields;为了能按 dataIp 认出节点,另给两份文档字段表里
都有的 nodes[].name / data_ip / private_ip(TPOPS 还有 hostname)。世界里的主库加两台备库,在平台上是同一个集中式
实例的三个节点:
  - 实例 ID、节点 ID、实例名取 model/platform_ids.py(世界种子确定,同一世界处处一致);
  - 版本:complete_kernel_version = identity.kernel(与 env.fingerprint 的版本串同源);大版本取 identity.datastore_version,
    没写用 V2.0-1.3(TPOPS-25.1.32 API 参考的响应示例里 505.2.1 内核对应的大版本);
  - 规格 vcpu / mem 取 host.cores / host.mem_bytes,磁盘大小取 host.disk_bytes(GB);
  - private_ips 照两份 API 参考的响应示例写成**一个**元素 "ip1 / ip2 / ip3"(主节点在前),适配层要能拆开;
  - 状态随平台模型变(model/platform_nodes.instance_status):有节点不正常(主机 fault / abnormal)→ ABNORMAL;
    否则有全量备份在跑(model/platform_backup.running_full)→ BACKING UP;否则 ACTIVE。节点状态:主机正常为 ACTIVE,
    否则 ABNORMAL。健康世界里(主机全程正常、不在备份窗口内)任何时刻结果都一样。
查询参数照文档:id / name 以 * 开头按后续内容模糊匹配,单独的 * 无效(回平台的参数错误);offset 默认 0,
limit 默认 100(1–100)。

扩展信息(key 必填,枚举 BackupSet / XbsaRoute,GaussDB API 参考的枚举表):两项都是 XBSA 第三方备份的配置;
本实例的备份走 NAS(与 api.tpops.backup.config 的 default_backup_method 一致),没有配 XBSA,value 回空串(假设)。
认不出的 key 回参数错误 [key]。
高级特性:列出文档示例里的 vector(向量数据库);世界里没有开启向量数据库的事实,按默认关闭给 off(假设)。
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Mapping, Sequence, Tuple

from ...api_platform import param_error
from ..model import platform_backup, platform_ids
from ..model import platform_nodes as pn
from ..model.platform_ids import NodeIds, PlatformIds
from . import _api_util as u

PORT = 8000
STATUS_ACTIVE = pn.INSTANCE_ACTIVE
STATUS_ABNORMAL = pn.INSTANCE_ABNORMAL
DATASTORE_TYPE = "GaussDB"
GAUSSDB_TYPE = "centralization_standard"     # GaussDB v3.3:集中式版实例
TPOPS_TYPE = "Ha"                            # TPOPS:集中式实例(分布式是 Combined / Enterprise)
VOLUME_TYPE = "ULTRAHIGH"
DEFAULT_DATASTORE_VERSION = "V2.0-1.3"
DEFAULT_MEM_BYTES = 549755813888             # 与统一环境 host.mem_bytes、wdr_report 的默认值一致
DEFAULT_DISK_BYTES = 4398046511104
GIB = 1024 ** 3
DEFAULT_OFFSET = 0
DEFAULT_LIMIT = 100
MAX_LIMIT = 100
IP_JOIN = " / "

EXTEND_KEYS = ("BackupSet", "XbsaRoute")     # 扩展信息 key 的枚举(GaussDB API 参考)
EXTEND_UNSET = ""                            # 没配 XBSA:value 为空串
FEATURES: Tuple[Dict[str, str], ...] = (
    {"name": "vector", "status": "off", "description": "向量数据库", "type": "boolean", "range": "on|off",
     "value": "off", "range_description": "是否允许创建向量索引,是否允许对向量引擎增加、修改和查询"},
)


# -- 实例列表 ----------------------------------------------------------------------------

def _ordered(ids: PlatformIds) -> List[NodeIds]:
    """主节点在前,其余按世界里的顺序。"""
    return sorted(ids.nodes, key=lambda n: n.role != platform_ids.ROLE_MASTER)


def _versions(st) -> Tuple[str, str]:
    ident = st.model.doc.section("identity") or {}
    return str(ident.get("datastore_version") or DEFAULT_DATASTORE_VERSION), st.model.identity.kernel


def _host_gb(st, key: str, default: int) -> int:
    host = st.model.doc.section("host") or {}
    return int(host.get(key, default)) // GIB


def datastore_version(st) -> str:
    """实例的大版本(引擎版本),规格、Agent 列表也用它。"""
    return _versions(st)[0]


def instance_status(st) -> str:
    """此刻的实例状态:ACTIVE / ABNORMAL / BACKING UP。"""
    backing_up = platform_backup.running_full(st, st.t) is not None
    return pn.instance_status(st, st.t, backing_up=backing_up)


def _node_status(st, n: NodeIds) -> str:
    return STATUS_ACTIVE if pn.node_view(st, n.node_name, st.t).healthy else STATUS_ABNORMAL


def _node(st, n: NodeIds, tpops: bool) -> Dict[str, Any]:
    out: Dict[str, Any] = {"id": n.node_id, "name": n.shown(platform_ids.TPOPS if tpops else platform_ids.GAUSSDB)}
    if tpops:
        out["hostname"] = n.hostname
    out.update({"role": n.role, "status": _node_status(st, n), "data_ip": n.data_ip, "private_ip": n.data_ip})
    return out


def _gaussdb_instance(st, ids: PlatformIds) -> Dict[str, Any]:
    version, kernel = _versions(st)
    nodes = _ordered(ids)
    return {
        "id": ids.instance_id, "status": instance_status(st), "name": ids.instance_name, "port": PORT,
        "type": GAUSSDB_TYPE,
        "datastore": {"type": DATASTORE_TYPE, "version": version, "complete_kernel_version": kernel},
        "volume": {"type": VOLUME_TYPE, "size": _host_gb(st, "disk_bytes", DEFAULT_DISK_BYTES)},
        "nodes": [_node(st, n, tpops=False) for n in nodes],
        "private_ips": [IP_JOIN.join(n.data_ip for n in nodes)],
        "flavor_info": {"vcpu": st.im.cores, "mem": _host_gb(st, "mem_bytes", DEFAULT_MEM_BYTES)},
    }


def _tpops_instance(st, ids: PlatformIds) -> Dict[str, Any]:
    version, _ = _versions(st)
    nodes = _ordered(ids)
    return {
        "id": ids.instance_id, "status": instance_status(st), "name": ids.instance_name, "port": PORT,
        "type": TPOPS_TYPE, "datastore": {"type": DATASTORE_TYPE, "version": version},
        "nodes": [_node(st, n, tpops=True) for n in nodes],
        "private_ips": [IP_JOIN.join(n.data_ip for n in nodes)],
    }


def _matches(value: str, pattern: Any) -> bool:
    if pattern is None:
        return True
    text = str(pattern)
    return text[1:] in value if text.startswith("*") else value == text


def _paging(query: Mapping[str, Any]) -> Tuple[int, int]:
    for key in ("id", "name"):
        if query.get(key) == "*":
            raise param_error(key)
    offset, limit = query.get("offset", DEFAULT_OFFSET), query.get("limit", DEFAULT_LIMIT)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise param_error("offset")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise param_error("limit")
    return offset, limit


def _listing(items: Sequence[Mapping[str, Any]], query: Mapping[str, Any],
             same_datastore: Callable[[str], bool]) -> Dict[str, Any]:
    offset, limit = _paging(query)
    hits = [it for it in items
            if _matches(it["id"], query.get("id")) and _matches(it["name"], query.get("name"))
            and (query.get("type") is None or str(query["type"]) == it["type"])
            and (query.get("datastore_type") is None or same_datastore(str(query["datastore_type"])))]
    return {"instances": list(hits[offset:offset + limit]), "total_count": len(hits)}


def gaussdb_instance_list(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    """GaussDB 的数据库类型过滤区分大小写。"""
    ids = platform_ids.ids_for(st.model)
    return _listing([_gaussdb_instance(st, ids)], request.query or {}, lambda v: v == DATASTORE_TYPE)


def tpops_instance_list(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    """TPOPS 25.1.32 起数据库类型过滤不区分大小写(24.7.30.10 区分;这里按宽的那个)。"""
    ids = platform_ids.ids_for(st.model)
    return _listing([_tpops_instance(st, ids)], request.query or {}, lambda v: v.lower() == DATASTORE_TYPE.lower())


# -- 扩展信息与高级特性 ----------------------------------------------------------------------

def extend_info(st, typed: Mapping[str, Any], request) -> Dict[str, str]:
    """两个平台同一口径:key 必须是枚举里的;本实例没配 XBSA,value 为空串。"""
    u.check_instance(st, typed.get("instance_id"))
    key = str(typed.get("key") or "")
    if key not in EXTEND_KEYS:
        raise param_error("key")
    return {"key": key, "value": EXTEND_UNSET}


def tpops_features(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    return {"features": [dict(f) for f in FEATURES]}


API_PROJECTORS = {
    "api.gaussdb.instance.list": gaussdb_instance_list,
    "api.tpops.instance.list": tpops_instance_list,
    "api.gaussdb.instance.extend_info": extend_info,
    "api.tpops.instance.extend_info": extend_info,
    "api.tpops.instance.features": tpops_features,
}
