"""管控 API 投影器:主机、机房、Agent、规格与实例周边配置。节点、主机状态全部取 model/platform_nodes。

  api.tpops.host.list                GET /gaussdb/v3/hosts                                 TPOPS API 参考「查询主机列表」
  api.tpops.host.check_results       GET /gaussdb/v3/hosts/{host_id}/detection-results     「查询主机标准化检查结果」
  api.tpops.datacenter.list          GET /gaussdb/v3/data-centers                          「查询机房列表」
  api.tpops.agent.list               GET /v3.2/instances                                   「查询实例 Agent 列表(推荐)」
  api.tpops.agent.status             GET /gaussdb/v3/instances/{id}/agent/status           「查询指定实例的 Agent 信息」
  api.gaussdb.engine.flavors         GET /gaussdb/v3.2/{project_id}/flavors                GaussDB API 参考「查询数据库规格」
  api.gaussdb.instance.deployment_form  GET /gaussdb/v3/{project_id}/deployment-form       「查询解决方案模板配置」
  api.gaussdb.tags.instance          GET .../instances/{id}/tags                            「查询实例标签」
  api.gaussdb.plugin.extensions      GET .../instances/{id}/plugin-extensions               「查询实例插件拓展功能」
  api.gaussdb.plugin.installed       GET .../instances/{id}/kernel-plugins                  「查询实例已安装的插件列表」
  api.gaussdb.log.persistence_status GET .../instances/{id}/log-persistence/status          「查询实例节点日志推送持久化开关状态」

口径与假设(字段照 catalog 与各接口的响应示例):
  - 主机:一个节点一台主机。id = platform_nodes.host_id,name 是世界里的主机名(与 TPOPS 组件列表的 hostname 相同),
    data_center / data_center_id 照 NodeView.dc(主库与同步备 DC01,异步备 DC02)与 platform_nodes.datacenter_id;
    规格取世界 host 一节(vcpus = cores,mem / data_disk_size 为 GB 整数);数据 IP 取世界的 data_ip,管理 IP 同数据 IP
    (假设:管理面与业务面同网),虚拟 IP、浮动 IP、IPv6 为 null;操作系统、CPU 型号、系统盘、存储类型照响应示例
    (kylin / x86 / intel / 40 GB / localssd,世界里没有这些事实);
  - 主机状态:正常(含 abnormal:主机在线、只是库异常)为 in_use(文档的「使用中」);宕机(platform.hosts 为 fault)为
    fault —— **文档的状态表里没有宕机这一项,fault 是假设**;status 过滤认英文取值,也认「使用中」「故障」;
  - 时间:主机纳管于很久以前(世界时间线的起点,每台错开几十分钟),created_at / updated_at 照示例带 +0800;
    updated_at 取主机状态最近一次变化的时刻,没变过取纳管完成时刻;job_id 是纳管任务 ID,async_task_error 为 null;
  - 主机标准化检查:纳管时做的一次检查(CPU 核数、内存、数据盘、操作系统、CPU 架构、SSH 端口、时钟同步),全部 passed,
    期望值与实际值都取主机规格;之后主机宕机也不改(检查结果是纳管时的快照);主机 ID 不对回 404 资源不存在;
  - 机房:DC01「本地机房」、DC02「异地机房」,hosts_num 为该机房的主机数;
  - Agent:版本照示例的命名 gaussdbv5_agent_<TPOPS 版本>,当前即最新(Completed);实例的 instance_status 全部节点正常为
    normal,否则 abnormal;节点 Agent:主机宕机的为 ABNORMAL,否则 WORKING;实例创建时刻在主机纳管之后,
    created_at 照示例写成东八区 "yyyy-mm-dd hh:mm:ss.mmm";upgrade_status 过滤:upgraded / unupgraded(当前是否最新);
  - 规格:一条,即本实例的规格:vcpus / ram 为字符串(示例写法),可用区是各节点所在 az,版本取实例大版本,
    spec_code 按示例的命名拼(<核数/4>xlarge、x86、内存核比 8、ha);ha_mode 只认集中式 centralization_standard;
  - 解决方案模板:三副本 triset(初始 3 节点、1 分片、3 副本,与世界的三个节点一致);别的模板名回参数错误 [solution];
  - 标签:本实例没有标签,回空列表;插件:没有装内核插件,已安装列表为空,查拓展功能回空数组;db_name 不是世界里的库
    回参数错误 [db_name];
  - 日志推送持久化:没有开启(off);按文档,关闭时 storage_mode、log_collect_ranges 为空,从未开启过的节点 obs_bucket、
    file_save_dir 为 null;节点 action_status 为 closed,node_status 随主机状态 normal / abnormal。
分页:offset 从 0 起,limit 默认 10(1–100);sort_key 只认各列表的字段名,sort_order 认 asc / desc。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence, Tuple

from ...api_platform import param_error
from .. import noise
from ..model import platform_nodes as pn
from ..model import platform_spec, platform_time as pt
from ..model.platform_changes import job_id
from . import _api_util as u
from .api_instance import GAUSSDB_TYPE, TPOPS_TYPE, datastore_version

GIB = 1024 ** 3
HOST_TYPE = "BMS"
SSH_PORT = 22
OS_INFO = {"os_type": "kylin", "os_version": "V200R010", "os_arch": "x86", "small_os_version": "kylin V10 SP1"}
CPU_SPEC = "intel"
ROOT_DISK_GB = 40
STORAGE_TYPE = "localssd"
HOST_IN_USE, HOST_FAULT = "in_use", "fault"
HOST_STATUS_LABEL = {HOST_IN_USE: "使用中", HOST_FAULT: "故障"}
DC_DESCRIPTION = {pn.DC_LOCAL: "本地机房", pn.DC_REMOTE: "异地机房"}
ONBOARD_AT = platform_spec.LONG_AGO          # 主机纳管:世界时间线的起点
ONBOARD_SPREAD_S = 3600.0
ONBOARD_TAKES_S = 25 * 60.0
INSTANCE_AFTER_S = 2 * 3600.0                # 实例在主机纳管后约两小时创建
ENGINE_NAME = "gaussdbv5"
AGENT_CURRENT = "gaussdbv5_agent_24.7.30.10"
AGENT_LAST = "gaussdbv5_agent_24.1.30"
AGENT_COMPLETED = "Completed"
AGENT_WORKING, AGENT_ABNORMAL = "WORKING", "ABNORMAL"
STATE_NORMAL, STATE_ABNORMAL = "normal", "abnormal"
FLAVOR_NAME = "GaussDB"
FLAVOR_GROUP = "normal"
SOLUTION = "triset"
SHARD_NUM = 1
INSTALLED_PLUGINS: Tuple[str, ...] = ()
LOG_SWITCH_OFF, LOG_ACTION_CLOSED = "off", "closed"
DETECT_PASSED = "passed"
SORT_ORDERS = ("asc", "desc")
HOST_SORT_KEYS = ("id", "name", "type", "status", "data_center_id", "created_at", "updated_at")
DETECT_SORT_KEYS = ("id", "name", "result")
DC_SORT_KEYS = ("id", "name", "hosts_num")


# -- 共用 -------------------------------------------------------------------------------

def _host_section(st) -> Mapping[str, Any]:
    return st.model.doc.section("host") or {}


def _cores(st) -> int:
    return int(_host_section(st).get("cores") or st.im.cores)


def _gb(st, key: str) -> int:
    return int(_host_section(st).get(key) or 0) // GIB


def _sorted(items: List[Dict[str, Any]], typed: Mapping[str, Any], fields: Sequence[str]) -> List[Dict[str, Any]]:
    """按 sort_key / sort_order 排序;不给 sort_key 保持自然顺序。sort_key 不在 fields 里或方向不对回参数错误。"""
    order = str(typed.get("sort_order") or SORT_ORDERS[0]).lower()
    if order not in SORT_ORDERS:
        raise param_error("sort_order")
    key = typed.get("sort_key")
    if key in (None, ""):
        return items
    if key not in fields:
        raise param_error("sort_key")
    return sorted(items, key=lambda it: it[key], reverse=order == SORT_ORDERS[1])


def _listing(items: List[Dict[str, Any]], typed: Mapping[str, Any], key: str,
             fields: Sequence[str]) -> Dict[str, Any]:
    ordered = _sorted(items, typed, fields)
    return {"total_count": len(ordered), key: u.page(ordered, typed)}


def _eq(value: Any, wanted: Any) -> bool:
    return wanted in (None, "") or str(value) == str(wanted)


# -- 主机 -------------------------------------------------------------------------------

def _onboard(st, v: pn.NodeView) -> float:
    return ONBOARD_AT + ONBOARD_SPREAD_S * noise.unit("plat-host-onboard", pn.ids(st).seed, v.ids.host)


def _changed_at(st, v: pn.NodeView) -> float:
    """主机状态最近一次变化的时刻(不晚于此刻);没变过取纳管完成时刻。"""
    line = next((h for h in pn.spec(st).hosts if h.node == v.name), None)
    points = [at for at, _ in (line.points if line else ()) if ONBOARD_AT < at <= st.t]
    return points[-1] if points else _onboard(st, v) + ONBOARD_TAKES_S


def _host_status(v: pn.NodeView) -> str:
    return HOST_FAULT if not v.up else HOST_IN_USE


def _host_item(st, v: pn.NodeView) -> Dict[str, Any]:
    ids, n = pn.ids(st), v.ids
    ip = {"manage_ip": n.data_ip, "data_ip": n.data_ip, "virtual_ip": None, "float_ip": None,
          "manage_ipv6": None, "data_ipv6": None, "virtual_ipv6": None, "float_ipv6": None}
    spec = {"vcpus": _cores(st), "cpu_spec": CPU_SPEC, "mem": _gb(st, "mem_bytes"), "root_disk_size": ROOT_DISK_GB,
            "data_disk_size": _gb(st, "disk_bytes"), "storage_type": STORAGE_TYPE}
    return {
        "id": pn.host_id(st, v.name), "name": n.hostname, "description": "", "type": HOST_TYPE, "ssh_port": SSH_PORT,
        "data_center": v.dc, "data_center_id": pn.datacenter_id(st, v.dc), "os": dict(OS_INFO), "spec": spec,
        "ip": ip, "instance_id": ids.instance_id, "instance_name": ids.instance_name, "node_id": n.node_id,
        "status": _host_status(v), "created_at": pt.iso_offset(st, _onboard(st, v)),
        "updated_at": pt.iso_offset(st, _changed_at(st, v)),
        "job_id": job_id(ids.seed, "host-onboard", n.host), "async_task_error": None,
    }


def _status_match(status: str, wanted: Any) -> bool:
    return wanted in (None, "") or str(wanted) in (status, HOST_STATUS_LABEL.get(status))


def host_list(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    items = [_host_item(st, v) for v in pn.nodes(st, st.t)]
    hits = [h for h in items
            if _eq(h["id"], typed.get("id")) and _eq(h["data_center_id"], typed.get("data_center_id"))
            and u.text_match(h["name"], typed.get("name")) and _eq(h["type"], typed.get("type"))
            and _status_match(h["status"], typed.get("status"))]
    return _listing(hits, typed, "hosts", HOST_SORT_KEYS)


def _host_by_id(st, host_id: Any) -> pn.NodeView:
    hit = next((v for v in pn.nodes(st, st.t) if pn.host_id(st, v.name) == str(host_id or "")), None)
    if hit is None:
        raise u.no_record()
    return hit


def _detections(st, v: pn.NodeView) -> List[Tuple[str, str, str]]:
    """(检测项, 说明, 期望值 = 实际值)。"""
    return [("CPU", "CPU核数", str(_cores(st))), ("MEMORY", "内存大小(GB)", str(_gb(st, "mem_bytes"))),
            ("DATA_DISK", "数据盘大小(GB)", str(_gb(st, "disk_bytes"))),
            ("OS", "操作系统版本", OS_INFO["small_os_version"]), ("ARCH", "CPU架构", OS_INFO["os_arch"]),
            ("SSH_PORT", "SSH端口", str(SSH_PORT)), ("NTP", "时钟同步", "enabled")]


def host_check_results(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    v = _host_by_id(st, typed.get("host_id"))
    seed = pn.ids(st).seed
    items = [{"id": pn.uuid_of("detection", seed, v.ids.host, name), "name": name, "description": desc,
              "expect_result": value, "actual_result": value, "result": DETECT_PASSED}
             for name, desc, value in _detections(st, v)]
    return _listing(items, typed, "detection_results", DETECT_SORT_KEYS)


def datacenter_list(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    views = pn.nodes(st, st.t)
    dcs = sorted({v.dc for v in views})
    items = [{"id": pn.datacenter_id(st, dc), "name": dc, "description": DC_DESCRIPTION.get(dc, dc),
              "hosts_num": sum(1 for v in views if v.dc == dc)} for dc in dcs]
    hits = [d for d in items if _eq(d["id"], typed.get("id")) and u.text_match(d["name"], typed.get("name"))]
    return _listing(hits, typed, "data_centers", DC_SORT_KEYS)


# -- Agent ------------------------------------------------------------------------------

def _agent_info() -> Dict[str, str]:
    return {"upgrade_status": AGENT_COMPLETED, "current_version": AGENT_CURRENT, "latest_version": AGENT_CURRENT,
            "last_version": AGENT_LAST}


def _created_text(st) -> str:
    seed = pn.ids(st).seed
    at = ONBOARD_AT + ONBOARD_SPREAD_S + INSTANCE_AFTER_S * (1.0 + noise.unit("plat-inst-created", seed))
    local = pt.real_local(st, at)
    return local.strftime("%Y-%m-%d %H:%M:%S.") + "%03d" % (local.microsecond // 1000)


def _instance_state(st) -> str:
    return STATE_NORMAL if all(v.healthy for v in pn.nodes(st, st.t)) else STATE_ABNORMAL


def _upgrade_match(info: Mapping[str, str], wanted: Any) -> bool:
    if wanted in (None, ""):
        return True
    done = info["current_version"] == info["latest_version"]
    return str(wanted) == ("upgraded" if done else "unupgraded")


def agent_list(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    ids = pn.ids(st)
    item = {"id": ids.instance_id, "name": ids.instance_name, "mode": TPOPS_TYPE, "created_at": _created_text(st),
            "engine_name": ENGINE_NAME, "engine_version": datastore_version(st),
            "instance_status": _instance_state(st), "agent_info": _agent_info()}
    keep = (_eq(item["id"], typed.get("instance_id")) and _eq(item["instance_status"], typed.get("instance_status"))
            and _eq(item["engine_name"], typed.get("engine_name"))
            and _eq(item["engine_version"], typed.get("engine_version"))
            and _upgrade_match(item["agent_info"], typed.get("upgrade_status")))
    hits = [item] if keep else []
    return {"total_count": len(hits), "instances": u.page(hits, typed)}


def agent_status(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    rows = [{"node_id": v.ids.node_id, "node_name": v.ids.shown(pn.TPOPS),
             "node_status": STATE_NORMAL if v.healthy else STATE_ABNORMAL,
             "agent_status": AGENT_WORKING if v.up else AGENT_ABNORMAL, "role": v.ids.role,
             "agent_info": _agent_info()} for v in pn.nodes(st, st.t)]
    return {"node_list": rows}


# -- 规格与部署形态 ------------------------------------------------------------------------

def _spec_code(st) -> str:
    return "gaussdb.opengauss.ee.m6.%dxlarge.x868.ha" % max(1, _cores(st) // 4)


def engine_flavors(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    zones = sorted({v.az for v in pn.nodes(st, st.t)})
    item = {"vcpus": str(_cores(st)), "ram": str(_gb(st, "mem_bytes")), "availability_zone": zones,
            "version": datastore_version(st), "name": FLAVOR_NAME, "spec_code": _spec_code(st),
            "az_status": {z: STATE_NORMAL for z in zones}, "group_type": FLAVOR_GROUP}
    keep = (_eq(item["version"], typed.get("version")) and _eq(item["spec_code"], typed.get("spec_code"))
            and _eq(GAUSSDB_TYPE, typed.get("ha_mode")))
    hits = [item] if keep else []
    return {"flavors": u.page(hits, typed), "total": len(hits)}


def deployment_form(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    if typed.get("instance_id") not in (None, ""):
        u.check_instance(st, typed["instance_id"])
    if not _eq(SOLUTION, typed.get("solution")):
        raise param_error("solution")
    count = len(pn.ids(st).nodes)
    return {"initial_node_num": count, "solution": SOLUTION, "shard_num": SHARD_NUM, "replica_num": count}


# -- 标签、插件、日志推送 -------------------------------------------------------------------

def instance_tags(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    return {"tags": [], "total_count": 0}


def plugin_installed(st, typed: Mapping[str, Any], request) -> List[str]:
    u.check_instance(st, typed.get("instance_id"))
    return list(INSTALLED_PLUGINS)


def plugin_extensions(st, typed: Mapping[str, Any], request) -> List[Dict[str, str]]:
    u.check_instance(st, typed.get("instance_id"))
    if st.model.catalog.database(str(typed.get("db_name") or "")) is None:
        raise param_error("db_name")
    if not str(typed.get("plugin_name") or ""):
        raise param_error("plugin_name")
    return []                                    # 没装任何内核插件:没有拓展功能


def _log_node(v: pn.NodeView) -> Dict[str, Any]:
    return {"node_id": v.ids.node_id, "node_name": v.ids.shown(pn.GAUSSDB), "node_role": v.ids.role,
            "node_status": STATE_NORMAL if v.healthy else STATE_ABNORMAL, "switch_status": LOG_SWITCH_OFF,
            "action_status": LOG_ACTION_CLOSED, "storage_mode": "", "obs_bucket": None, "file_save_dir": None,
            "file_save_days": None, "log_collect_ranges": []}


def log_persistence_status(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    ids = pn.ids(st)
    return {"instance_id": ids.instance_id, "instance_name": ids.instance_name, "cluster_mode": TPOPS_TYPE,
            "switch_status": LOG_SWITCH_OFF, "storage_mode": "", "obs_bucket": None, "save_base_dir": "",
            "file_save_days": None, "log_collect_ranges": [],
            "current_nodes": [_log_node(v) for v in pn.nodes(st, st.t)]}


API_PROJECTORS = {
    "api.tpops.host.list": host_list,
    "api.tpops.host.check_results": host_check_results,
    "api.tpops.datacenter.list": datacenter_list,
    "api.tpops.agent.list": agent_list,
    "api.tpops.agent.status": agent_status,
    "api.gaussdb.engine.flavors": engine_flavors,
    "api.gaussdb.instance.deployment_form": deployment_form,
    "api.gaussdb.tags.instance": instance_tags,
    "api.gaussdb.plugin.extensions": plugin_extensions,
    "api.gaussdb.plugin.installed": plugin_installed,
    "api.gaussdb.log.persistence_status": log_persistence_status,
}
