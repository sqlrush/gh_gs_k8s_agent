"""管控 API 投影器:跨区域容灾。数据取平台剧本 platform.dr(model/platform_spec.DrSpec)与平台监控的 FORDR 指标。

  api.gaussdb.dr.relations GET /gaussdb/v3.5/{project_id}/disaster-recovery/relations GaussDB API 参考 24.7.30.10 §4.19.2
  api.gaussdb.dr.monitor  GET /gaussdb/v3.5/{project_id}/instances/{id}/disaster-recovery/monitor  §4.19.1
  api.gaussdb.dr.operation_history  GET /gaussdb/v3/{project_id}/instances/{id}/disaster-recovery/records
                                    GaussDB API 参考 25.1.32 §4.18.16
  api.tpops.dr.relations  GET /gaussdb/v3.6/disaster-recovery/relations  TPOPS API 参考 24.7.30.10 §4.18.2
  api.tpops.dr.monitor  GET /gaussdb/v3.6/instances/{id}/disaster-recovery/monitor  §4.18.4
  api.tpops.dr.operation_history  GET /gaussdb/v3/instances/{id}/disaster-recovery/records  §4.18.3

口径:
  - 世界没有 platform.dr(没有跨区域容灾):关系列表回空(total 0)、操作记录回空、监控回 400 DBS.280638
    「容灾关系记录不存在。」(_api_util.no_dr)——有意为之。
  - 有 platform.dr:本实例是容灾主实例(disaster_role master),对端是 dr.peer(备 Region 的同名实例);一条流式(dr.type)
    容灾关系,状态 normal。关系 ID、同步 ID(synchronization_id)、对端实例 ID / 项目 ID / 数据 IP 按世界种子与对端名派生
    (UUID / 32 位十六进制,同一世界处处一致);任务名写成 "DR-<对端实例名>";本端数据 IP 为三个节点(主节点在前)逗号分隔。
    created / updated 照文档字段表(Z 指时区偏移,+0800)写成带 +0800 的串;假设容灾在 T 前约 37 天搭建,耗时约 5 分钟。
    Region 编码与项目名平台模型里没有,按常量给(本端 REGION_LOCAL、对端 REGION_PEER,项目名 = Region + "_GaussDB")。
  - 监控:status 在容灾链路的源节点(dr.link)在线时为 archive(主集群日志流式复制中),源节点宕机为 archive_fail;
    rpo / rto 取该节点此刻的 FORDR 指标 rds176_streaming_dr_rpo / rds177_streaming_dr_rto(platform_db_metrics,与监控曲线同源),
    写成整数秒的字符串;rpo_threshold / rto_threshold 取 DrSpec(秒);没有切换在进行,两个进度为空串。
    disaster_type 与本实例的容灾类型不同、或 TPOPS 给了不是本关系的 synchronization_id:同样回容灾关系记录不存在。
  - 操作记录:一条搭建容灾的记录(action "dr_<类型>_establish",status success,created_at / updated_at 照响应示例是带 Z 的
    UTC 串,extended_info 照示例给空结构);entity_type 只认 dr,entity_id 认关系 ID 或同步 ID,对不上回空列表。
  - 关系列表过滤:instance_id 不是本实例回空;instance_name 按相等(以 * 开头按包含);dr_role / dr_type / dr_status 按相等。
  - 分页:offset 条数偏移,limit 默认 100(1–100)。
  - 输出里不用以 link 结尾的键名(敏感字段规则会把它当成链接剔除),容灾源节点只在内部使用。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from ..model import platform_metrics
from ..model import platform_nodes as pn
from ..model import platform_time as pt
from ..model.platform_ids import INSTANCE_SUFFIX, hex32
from ..model.platform_spec import DrSpec
from . import _api_util as u

DR_AGE_S = 37 * u.DAY + 4 * 3600.0 + 12 * 60.0 + 36.0
DR_SETUP_S = 5 * 60.0 + 4.0
ROLE_MASTER = "master"
STATUS_NORMAL = "normal"
MONITOR_OK, MONITOR_FAIL = "archive", "archive_fail"
ENTITY_DR = "dr"
RECORD_SUCCESS = "success"
REGION_LOCAL, REGION_PEER = "region-1", "region-2"
PROJECT_NAME_SUFFIX = "_GaussDB"
MASTER_TAG = "STREAM_DISASTER_RELATION_MASTER_TAG"
INSTANCE_STATUS = {pn.INSTANCE_ACTIVE: "normal", pn.INSTANCE_ABNORMAL: "abnormal", pn.INSTANCE_BACKING_UP: "backup"}
RPO_METRIC, RTO_METRIC = "rds176_streaming_dr_rpo", "rds177_streaming_dr_rto"
LIST_DEFAULT_LIMIT = 100
PEER_NET = "10.40.%d.%d"
PEER_NODES = 3


# -- 关系 ------------------------------------------------------------------------------

def _dr(st) -> Optional[DrSpec]:
    return pn.spec(st).dr


def relation_id(st, dr: DrSpec) -> str:
    return pn.uuid_of("dr-relation", pn.ids(st).seed, dr.peer)


def synchronization_id(st, dr: DrSpec) -> str:
    return pn.uuid_of("dr-sync", pn.ids(st).seed, dr.peer)


def established() -> float:
    """容灾搭建完成的场景时刻(开始于其前 DR_SETUP_S)。"""
    return -DR_AGE_S + DR_SETUP_S


def _peer_ips(st, dr: DrSpec) -> str:
    h = int(hex32("dr-peer-ip", pn.ids(st).seed, dr.peer), 16)
    return ",".join(PEER_NET % (h % 200 + 1, 10 + i) for i in range(PEER_NODES))


def _region_info(st, dr: DrSpec, local: bool) -> Dict[str, Any]:
    ids = pn.ids(st)
    if local:
        nodes = sorted(ids.nodes, key=lambda n: n.role != "master")
        return {"region_code": REGION_LOCAL, "instance_id": ids.instance_id, "project_id": ids.project_id,
                "project_name": REGION_LOCAL + PROJECT_NAME_SUFFIX, "ip_address": ",".join(n.data_ip for n in nodes)}
    return {"region_code": REGION_PEER, "instance_id": hex32("dr-peer", ids.seed, dr.peer) + INSTANCE_SUFFIX,
            "project_id": hex32("dr-peer-project", ids.seed, dr.peer),
            "project_name": REGION_PEER + PROJECT_NAME_SUFFIX, "ip_address": _peer_ips(st, dr)}


def _relation(st, dr: DrSpec, tpops: bool) -> Dict[str, Any]:
    ids = pn.ids(st)
    out: Dict[str, Any] = {
        "name": "DR-%s" % dr.peer, "created": pt.iso_offset(st, -DR_AGE_S), "updated": pt.iso_offset(st, established()),
        "id": relation_id(st, dr), "synchronization_id": synchronization_id(st, dr), "status": STATUS_NORMAL,
        "precheck_failed_reason": "", "disaster_type": dr.type, "disaster_role": ROLE_MASTER,
        "slave_region_instance_info": _region_info(st, dr, False),
        "master_region_instance_info": _region_info(st, dr, True),
        "instance_id": ids.instance_id, "instance_name": ids.instance_name,
    }
    if tpops:
        return dict(out, action=[MASTER_TAG], skip_monitor=False, bind_disaster_recovery_relations=None)
    status = INSTANCE_STATUS.get(pn.instance_status(st, st.t), "normal")
    return dict(out, instance_status=status, actions=[MASTER_TAG], bind_disaster_recovery_relations=None)


def _relation_hit(st, dr: DrSpec, typed: Mapping[str, Any]) -> bool:
    ids = pn.ids(st)
    wants = (("dr_role", ROLE_MASTER), ("dr_type", dr.type), ("dr_status", STATUS_NORMAL))
    if any(typed.get(k) not in (None, "") and str(typed[k]) != v for k, v in wants):
        return False
    return u.check_instance_opt(st, typed) and u.text_match(ids.instance_name, typed.get("instance_name"))


def _relations(st, typed: Mapping[str, Any], tpops: bool) -> Dict[str, Any]:
    dr = _dr(st)
    items = [_relation(st, dr, tpops)] if dr is not None and _relation_hit(st, dr, typed) else []
    return {"total": len(items), "relations": u.page(items, typed, default_limit=LIST_DEFAULT_LIMIT)}


def gaussdb_relations(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    return _relations(st, typed, False)


def tpops_relations(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    return _relations(st, typed, True)


# -- 监控 ------------------------------------------------------------------------------

def _seconds_text(value: Optional[float]) -> str:
    return "" if value is None else "%d" % int(round(value))


def monitor_values(st, dr: DrSpec) -> Dict[str, Optional[float]]:
    """此刻的 RPO / RTO(秒,FORDR 指标同源);源节点没有数据为 None。"""
    return {"rpo": platform_metrics.value_at(st, dr.link, RPO_METRIC, st.t),
            "rto": platform_metrics.value_at(st, dr.link, RTO_METRIC, st.t)}


def _monitor(st, typed: Mapping[str, Any]) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    dr = _dr(st)
    if dr is None or str(typed.get("disaster_type") or "") != dr.type:
        raise u.no_dr()
    sync = typed.get("synchronization_id")
    if sync not in (None, "") and str(sync) != synchronization_id(st, dr):
        raise u.no_dr()
    up = pn.node_view(st, dr.link, st.t).up
    vals = monitor_values(st, dr) if up else {"rpo": None, "rto": None}
    return {"instance_id": pn.ids(st).instance_id, "status": MONITOR_OK if up else MONITOR_FAIL,
            "rpo": _seconds_text(vals["rpo"]), "rto": _seconds_text(vals["rto"]),
            "rpo_threshold": _seconds_text(dr.rpo_threshold_s), "rto_threshold": _seconds_text(dr.rto_threshold_s),
            "switchover_progress": "", "failover_progress": ""}


def gaussdb_monitor(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    return _monitor(st, typed)


def tpops_monitor(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    return _monitor(st, typed)


# -- 操作记录 ----------------------------------------------------------------------------

def _records(st, dr: DrSpec) -> List[Dict[str, Any]]:
    ids = pn.ids(st)
    at = established()
    return [{
        "id": pn.uuid_of("dr-record", ids.seed, dr.peer, "establish"), "action": "dr_%s_establish" % dr.type,
        "status": RECORD_SUCCESS, "message": "", "entity_id": relation_id(st, dr), "entity_type": ENTITY_DR,
        "job_id": pn.uuid_of("job", ids.seed, "dr-establish", dr.peer), "instance_id": ids.instance_id,
        "created_at": pt.iso_z(st, at), "updated_at": pt.iso_z(st, at),
        "extended_info": {"allExtras": {}, "extraKeys": [], "extra": {}},
    }]


def _entity_hit(st, dr: DrSpec, typed: Mapping[str, Any]) -> bool:
    if str(typed.get("entity_type") or "") != ENTITY_DR:
        return False
    return str(typed.get("entity_id") or "") in (relation_id(st, dr), synchronization_id(st, dr))


def operation_history(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    dr = _dr(st)
    items = _records(st, dr) if dr is not None and _entity_hit(st, dr, typed) else []
    return {"records": u.page(items, typed, default_limit=LIST_DEFAULT_LIMIT)}


API_PROJECTORS = {
    "api.gaussdb.dr.relations": gaussdb_relations,
    "api.gaussdb.dr.monitor": gaussdb_monitor,
    "api.gaussdb.dr.operation_history": operation_history,
    "api.tpops.dr.relations": tpops_relations,
    "api.tpops.dr.monitor": tpops_monitor,
    "api.tpops.dr.operation_history": operation_history,
}
