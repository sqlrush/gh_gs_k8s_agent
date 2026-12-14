"""管控 API 投影器:存储空间、WDR / ASP 报告、资源管理、FFIC 日志、Dorado 存储池。

  api.gaussdb.instance.volume_usage   GET  /gaussdb/v3/{project_id}/instances/{id}/volume-usage
  api.gaussdb.wdr.results             GET  /gaussdb/v3/{project_id}/instances/{id}/wdr-snapshots
  api.gaussdb.wdr.switch              GET  /gaussdb/v3/{project_id}/instances/{id}/wdr-snapshot/status
  api.gaussdb.wdr.download            POST /gaussdb/v3/{project_id}/instances/{id}/wdr-snapshots/download
  api.tpops.wdr.results / switch / download                 TPOPS 同名接口(路径无项目 ID)
  api.gaussdb.asp.results             GET  /gaussdb/v3/{project_id}/instances/{id}/asp
  api.gaussdb.asp.switch              GET  /gaussdb/v3/{project_id}/instances/{id}/asp/status
  api.gaussdb.resource.cgroups        GET  /gaussdb/v3/{project_id}/instances/{id}/workload-manager/cgroups
  api.gaussdb.resource.pool_limits    GET  /gaussdb/v3/{project_id}/instances/{id}/workload-manager/resource-pool-params
  api.gaussdb.resource.pools          GET  /gaussdb/v3/{project_id}/instances/{id}/workload-manager/resource-pools
  api.gaussdb.ffic.files              POST /gaussdb/v3/{project_id}/instances/{id}/list-ffic
  api.gaussdb.storage.dorado_pools    GET  /gaussdb/v3/{project_id}/dorado-storage-pools

口径与假设(字段照 hw-api-catalog 的 response_fields 与两份 API 参考的响应示例):
  - 实例 ID 不是本实例 → 404 DBS.200002;参数格式不对 → 400 参数错误。
  - 存储空间:主节点数据盘的已用 / 容量(model/platform_disk,与平台磁盘使用率曲线同源),单位 GB,一位小数的字符串。
  - WDR 快照开关:主节点 enable_wdr_snapshot 为 on 时 ON;start_time / end_time 是库内可见 WDR 快照(State.snapshots,
    与 wdr 家族同源)最早 / 最新一个的生成时刻,照示例写成 "yyyy-mm-dd hh:mm:ss.ffffff+08";关闭或没有快照给空串。
    ASP 开关同理看 enable_asp。
  - WDR / ASP 采集结果:这两个接口列的是在平台上手工发起的报告导出任务,世界里没人发起过,回空列表、total_count 0;
    offset ≥ 0、limit 1–100、时间窗照常校验。报告下载链接一律不给。
  - WDR 下载:没有导出任务。GaussDB 的 job_id 可选,不给回文档的成功体 {};给了查不到回 404 DBS.280011。
    TPOPS 的 job_id 必填,一律 404 DBS.280011(有意为之:没有可下载的报告)。
  - 资源管理:实例没有建过控制组和资源池(没开负载管理),控制组、资源池回空列表、total_count 0(资源池照示例
    包两层 resource_pools);type 必填、不能为空。资源池参数上限取主节点:max_dynamic_memory = 世界 memory 一节的
    最大动态内存(与 memvac 家族 gs_total_memory_detail 同源),shared_buffer = shared_buffers 参数,都写成 "256GB" 这样;
    max_connections = max_connections 参数;max_concurrency 不能超过连接数上限,取同值。
  - FFIC 日志:世界里没有 SQL 触发故障现场捕获,回空列表;node_ids 不能为空,时间窗键是 start_time_utc / end_time_utc。
  - Dorado 存储池:实例用本地盘(数据盘类型 ULTRAHIGH,与实例列表一致),没有 Dorado 存储池,回空列表。
同一世界、同一参数、同一时刻结果确定,与调用方连在哪个实例上无关。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from ...api_platform import param_error
from ..model import memvac_mem, platform_changes, platform_disk
from ..model import platform_nodes as pn
from ..model import platform_time as pt
from . import _api_util as u

GB_DIGITS = "%.1f"
SWITCH_ON, SWITCH_OFF = "ON", "OFF"
PARAM_ON = "on"
SNAPSHOT_STAMP = "%Y-%m-%d %H:%M:%S.%f"
SNAPSHOT_TZ = "+08"
MB_PER_GB = 1024
DYNAMIC_MEMORY_KEY = "max_dynamic_mb"
WINDOW_SPAN = 7 * u.DAY


# -- 共用 -----------------------------------------------------------------------------

def _primary(st):
    return pn.node_state(st, pn.primary_name(st))


def _empty_page(typed: Mapping[str, Any]) -> List[Any]:
    """空列表也照常校验 offset / limit(offset 从 0 起)。"""
    return u.page([], typed)


def _required_text(typed: Mapping[str, Any], key: str) -> str:
    text = str(typed.get(key) or "").strip()
    if not text:
        raise param_error(key)
    return text


def _switch(st, param: str) -> str:
    value = str(_primary(st).param(param, "") or "").lower()
    return SWITCH_ON if value == PARAM_ON else SWITCH_OFF


# -- 存储空间 -------------------------------------------------------------------------

def gaussdb_volume_usage(st, typed: Mapping[str, Any], request) -> Dict[str, str]:
    u.check_instance(st, typed.get("instance_id"))
    ns = _primary(st)
    used = platform_disk.used_bytes(ns, st.t) / platform_disk.GIB
    total = platform_disk.capacity_bytes(ns) / platform_disk.GIB
    return {"used": GB_DIGITS % used, "total": GB_DIGITS % total}


# -- WDR / ASP ------------------------------------------------------------------------

def _report_jobs(st, typed: Mapping[str, Any]) -> List[Any]:
    """平台上手工发起的报告导出任务:世界里没有。时间窗与分页照常校验。"""
    u.check_instance(st, typed.get("instance_id"))
    u.window(st, typed, default_span=WINDOW_SPAN)
    return _empty_page(typed)


def wdr_results(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    return {"wdr_snapshots": _report_jobs(st, typed), "total_count": 0}


def _snapshot_text(st, t: Optional[float]) -> str:
    return "" if t is None else pt.real_local(st, t).strftime(SNAPSHOT_STAMP) + SNAPSHOT_TZ


def wdr_switch(st, typed: Mapping[str, Any], request) -> Dict[str, str]:
    u.check_instance(st, typed.get("instance_id"))
    status = _switch(st, "enable_wdr_snapshot")
    snaps = _primary(st).snapshots() if status == SWITCH_ON else []
    first = snaps[0].t if snaps else None
    last = snaps[-1].t if snaps else None
    return {"status": status, "start_time": _snapshot_text(st, first), "end_time": _snapshot_text(st, last)}


def gaussdb_wdr_download(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    if typed.get("job_id") not in (None, ""):
        raise u.no_record()
    return {}


def tpops_wdr_download(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    _required_text(typed, "job_id")
    raise u.no_record()


def gaussdb_asp_results(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    return {"asp": _report_jobs(st, typed), "total_count": 0}


def gaussdb_asp_switch(st, typed: Mapping[str, Any], request) -> Dict[str, str]:
    u.check_instance(st, typed.get("instance_id"))
    return {"status": _switch(st, "enable_asp")}


# -- 资源管理 -------------------------------------------------------------------------

def _paged_if_given(typed: Mapping[str, Any]) -> List[Any]:
    """资源管理的 offset / limit 是可选字符串,不传查全部;传了照常校验。"""
    if typed.get("offset") in (None, "") and typed.get("limit") in (None, ""):
        return []
    return _empty_page({k: v for k, v in typed.items() if k in ("offset", "limit") and v not in (None, "")})


def gaussdb_resource_cgroups(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    _required_text(typed, "type")
    return {"total_count": 0, "cgroups": _paged_if_given(typed)}


def gaussdb_resource_pools(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    _required_text(typed, "type")
    return {"resource_pools": {"total_count": 0, "resource_pools": _paged_if_given(typed)}}


def _mb_text(mb: float) -> str:
    whole = int(round(mb))
    return "%dGB" % (whole // MB_PER_GB) if whole % MB_PER_GB == 0 else "%dMB" % whole


def gaussdb_resource_pool_limits(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    ns = _primary(st)
    dynamic_mb = memvac_mem.instance_mem(ns, DYNAMIC_MEMORY_KEY)
    shared = platform_changes.display(ns, "shared_buffers", str(ns.param("shared_buffers", "") or ""))
    connections = int(ns.param("max_connections", "0") or 0)
    return {"max_dynamic_memory": _mb_text(dynamic_mb), "shared_buffer": shared,
            "max_connections": connections, "max_concurrency": connections}


# -- FFIC 与 Dorado -------------------------------------------------------------------

def gaussdb_ffic_files(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    u.nodes_of(st, typed.get("node_ids"))
    u.window(st, typed, start_key="start_time_utc", end_key="end_time_utc", required=True)
    return {"total": 0, "ffic_log_file_infos": []}


def gaussdb_storage_dorado_pools(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    return {"storage_pools": []}


API_PROJECTORS = {
    "api.gaussdb.instance.volume_usage": gaussdb_volume_usage,
    "api.gaussdb.wdr.results": wdr_results,
    "api.gaussdb.wdr.switch": wdr_switch,
    "api.gaussdb.wdr.download": gaussdb_wdr_download,
    "api.tpops.wdr.results": wdr_results,
    "api.tpops.wdr.switch": wdr_switch,
    "api.tpops.wdr.download": tpops_wdr_download,
    "api.gaussdb.asp.results": gaussdb_asp_results,
    "api.gaussdb.asp.switch": gaussdb_asp_switch,
    "api.gaussdb.resource.cgroups": gaussdb_resource_cgroups,
    "api.gaussdb.resource.pool_limits": gaussdb_resource_pool_limits,
    "api.gaussdb.resource.pools": gaussdb_resource_pools,
    "api.gaussdb.ffic.files": gaussdb_ffic_files,
    "api.gaussdb.storage.dorado_pools": gaussdb_storage_dorado_pools,
}
