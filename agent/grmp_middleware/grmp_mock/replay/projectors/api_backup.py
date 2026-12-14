"""管控 API 投影器:备份与恢复。数据全部取 model/platform_backup(备份记录、可恢复时间段)与平台剧本的备份策略。

  api.gaussdb.backup.list               GET /gaussdb/v3.2/{project_id}/backups                    GaussDB API 参考 §查询备份列表
  api.gaussdb.backup.differential_list  GET /gaussdb/v3/{project_id}/instances/{id}/differential-backups
  api.gaussdb.backup.policy             GET /gaussdb/v3/{project_id}/instances/{id}/backups/policy
  api.gaussdb.backup.config             GET /gaussdb/v3/{project_id}/instances/{id}/backups/config
  api.gaussdb.backup.restore_windows    GET /gaussdb/v3/{project_id}/instances/{id}/restore-time
  api.tpops.backup.list / differential_list / policy / config / restore_windows        TPOPS 同名接口(路径无项目 ID)
  api.tpops.backup.archive_path         GET /gaussdb/v3/instances/{id}/archive-log-path
  api.tpops.backup.detail               GET /gaussdb/v3/instances/{id}/backups/detail
  api.tpops.backup.restore_detail       GET /gaussdb/v3/instances/{id}/recovery/detail

口径(字段照 hw-api-catalog 的 response_fields 与两份 API 参考的响应示例):
  - 备份状态:进行中 BUILDING、成功 COMPLETED、失败 FAILED;type:自动 auto、手动 manual;backup_method 为 Physics;
    begin_time / end_time 照响应示例写成带 +0800 的串(进行中的 end_time 为 null);size 单位 MB(进行中、失败为 0);
    名字照示例 "GaussDB-<实例名>-<UTC 时刻到毫秒>";detail_message 成功为 success、失败为失败原因;
  - 备份列表只列全量备份,差量备份走差量列表;差量备份默认关闭(差量周期 0),此时差量列表为空;
  - 时间窗按备份开始时刻过滤;备份列表不给时间窗不过滤,差量列表不给时默认最近一天(文档写的默认值);新的在前;
  - 可恢复时间段:按 date(UTC 日期)截到当天 [00:00, 24:00) UTC,且不晚于此刻,毫秒时间戳;
  - 扩展配置(假设,与派生口径一致):不限流(rate_limit 0,每晚备份约 25 分钟读完 1.5 TB 只有不限流才对得上)、
    差量预取 64 页、不启用备机备份(备份在主节点上做)、开启压缩(close_compression false,压缩比约 0.38);
    TPOPS 另给备份介质 PHYSICAL_BACKUP、备份方式 NAS(照响应示例);
  - 策略:TPOPS 的字段表把差量周期写成 differential_priod(字符串),响应示例是 differential_period(整数),两个都给;
  - 归档路径:取主节点 archive_command(cp %p <目录>/%f)里的目录;archive_mode 不是 on 时回空串(文档:空串 = 没开归档);
  - 备份详情:按 backup_id 或备份任务的 job_id 查,查不到回 404 资源不存在;备份在主节点上做;
  - 恢复详情:世界里没有恢复任务,一律回 404 资源不存在(有意为之:没有恢复任务时平台查不到工作流)。
"""
from __future__ import annotations

import datetime as _dt
import re
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ...api_platform import param_error
from ..model import platform_backup as pb
from ..model import platform_changes, platform_time as pt
from ..model.platform_ids import hex32
from ..model.platform_nodes import ids, primary_name, spec
from . import _api_util as u

MB = 1024.0 * 1024.0
SIZE_DIGITS = 6
STATUS = {pb.SUCCESS: "COMPLETED", pb.FAILED: "FAILED", pb.RUNNING: "BUILDING"}
BACKUP_METHOD = "Physics"
DATASTORE_TYPE = "GaussDB"
DEFAULT_DATASTORE_VERSION = "V2.0-1.3"       # 与实例列表同源:identity.datastore_version,没写用它
LIST_DEFAULT_LIMIT = 100
DIFF_DEFAULT_SPAN = 86400.0
SCHEMA_INSTANCE = "INSTANCE"
CONFIG = {"rate_limit": 0, "prefetch_block": 64, "enable_standby_backup": False, "close_compression": False}
TPOPS_CONFIG_EXTRA = {"default_backup_media_type": "PHYSICAL_BACKUP", "default_backup_method": "NAS"}
POLICY_EXTRA = {"rate_limit": 0, "prefetch_block": 64, "file_split_size": 4, "enable_standby_backup": False}
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ARCHIVE_DIR = re.compile(r"(\S+)/%f")


# -- 备份记录 ----------------------------------------------------------------------------

def _datastore(st) -> Dict[str, str]:
    ident = st.model.doc.section("identity") or {}
    return {"type": DATASTORE_TYPE, "version": str(ident.get("datastore_version") or DEFAULT_DATASTORE_VERSION)}


def _name(st, b: pb.Backup) -> str:
    """照示例:GaussDB-<实例名>-<UTC 年月日时分秒毫秒>。"""
    ms = pt.epoch_ms(st, b.start)
    stamp = _dt.datetime.fromtimestamp(ms // 1000, _dt.timezone.utc)
    return "GaussDB-%s-%s%03d" % (ids(st).instance_name, stamp.strftime("%Y%m%d%H%M%S"), ms % 1000)


def _size_mb(b: pb.Backup, t: float) -> float:
    return round(b.size_bytes / MB, SIZE_DIGITS) if b.status_at(t) == pb.SUCCESS else 0.0


def _backup_item(st, b: pb.Backup, t: float) -> Dict[str, Any]:
    status = b.status_at(t)
    end = b.end_at(t)
    return {
        "id": b.key, "name": _name(st, b), "instance_id": ids(st).instance_id, "status": STATUS[status],
        "type": "auto" if b.auto else "manual", "size": _size_mb(b, t),
        "begin_time": pt.iso_offset(st, b.start), "end_time": pt.iso_offset(st, end) if end is not None else None,
        "detail_message": {pb.SUCCESS: "success", pb.FAILED: b.reason or "backup failed"}.get(status, ""),
        "backup_method": BACKUP_METHOD, "datastore": _datastore(st),
    }


def _bounds(st, typed: Mapping[str, Any], default_span: Optional[float]) -> Optional[Tuple[float, float]]:
    """begin_time / end_time → (起, 止);都没给:default_span 为 None 时不过滤,否则取最近 default_span。"""
    has_a = typed.get("begin_time") not in (None, "")
    has_b = typed.get("end_time") not in (None, "")
    if not has_a and not has_b and default_span is None:
        return None
    span = default_span if default_span is not None else 1000 * u.DAY
    return u.window(st, typed, "begin_time", "end_time", default_span=span)


def _full_backups(st, typed: Mapping[str, Any]) -> List[pb.Backup]:
    if not u.check_instance_opt(st, typed):
        return []
    bounds = _bounds(st, typed, None)
    out = []
    for b in pb.backups_at(st, st.t):
        if b.type != pb.FULL:
            continue
        if typed.get("backup_id") not in (None, "") and b.key != str(typed["backup_id"]):
            continue
        if typed.get("backup_type") not in (None, "") and ("auto" if b.auto else "manual") != str(typed["backup_type"]):
            continue
        if bounds is None or u.in_window(b.start, *bounds):
            out.append(b)
    return sorted(out, key=lambda b: -b.start)


def backup_list(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    items = _full_backups(st, typed)
    shown = u.page(items, typed, default_limit=LIST_DEFAULT_LIMIT)
    return {"backups": [_backup_item(st, b, st.t) for b in shown], "total_count": len(items)}


def differential_list(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    bounds = _bounds(st, typed, DIFF_DEFAULT_SPAN)
    items = sorted((b for b in pb.backups_at(st, st.t) if b.type == pb.DIFF and u.in_window(b.start, *bounds)),
                   key=lambda b: -b.start)
    shown = u.page(items, typed, default_limit=LIST_DEFAULT_LIMIT)
    keys = ("id", "name", "status", "size", "begin_time", "end_time")
    return {"differential_backups": [{k: _backup_item(st, b, st.t)[k] for k in keys} for b in shown],
            "total_count": len(items)}


# -- 策略与配置 ----------------------------------------------------------------------------

def _check_schema(typed: Mapping[str, Any]) -> None:
    value = typed.get("schema_type")
    if value not in (None, "") and str(value).upper() != SCHEMA_INSTANCE:
        raise param_error("schema_type")


def _policy(st) -> Dict[str, Any]:
    pol = spec(st).policy
    return {"keep_days": pol.keep_days, "start_time": pt.shown_window(st, pol.start_time), "period": pol.period,
            "differential_period": pol.differential_period}


def gaussdb_policy(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    _check_schema(typed)
    return {"backup_policy": dict(_policy(st), **POLICY_EXTRA)}


def tpops_policy(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    pol = _policy(st)
    return {"backup_policy": dict(pol, differential_priod=str(pol["differential_period"]), **POLICY_EXTRA)}


def gaussdb_config(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    return dict(CONFIG)


def tpops_config(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    return dict(CONFIG, **TPOPS_CONFIG_EXTRA)


# -- 可恢复时间段 ----------------------------------------------------------------------------

def _day_bounds(st, typed: Mapping[str, Any]) -> Tuple[float, float]:
    text = str(typed.get("date") or "")
    if not _DATE.match(text):
        raise param_error("date")
    start = pt.parse_time(st, text)
    if start is None:
        raise param_error("date")
    return start, start + u.DAY


def restore_windows(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    _check_schema(typed)
    day_a, day_b = _day_bounds(st, typed)
    out = []
    for a, b in pb.restore_windows(st, st.t):
        lo, hi = max(a, day_a), min(b, day_b, st.t)
        if hi > lo:
            out.append({"start_time": pt.epoch_ms(st, lo), "end_time": pt.epoch_ms(st, hi)})
    return {"restore_time": out}


# -- 归档路径、备份详情、恢复详情 ----------------------------------------------------------------

def archive_dir(st) -> str:
    """主节点此刻的归档目录;没开归档为空串。"""
    params = st.model.identity.params_at(st.t, st.model.doc.primary().name)
    if str(params.get("archive_mode", "off")).lower() != "on":
        return ""
    hit = _ARCHIVE_DIR.search(str(params.get("archive_command", "")))
    return hit.group(1) if hit else ""


def archive_path(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    return {"path": archive_dir(st)}


def _job_of(st, b: pb.Backup) -> str:
    """备份任务的 job_id(与任务中心里那条备份任务同一个,model/platform_changes 的取法)。"""
    return platform_changes.job_id(ids(st).seed, "backup", b.key)


def _find_backup(st, typed: Mapping[str, Any]) -> pb.Backup:
    backup_id, job = typed.get("backup_id"), typed.get("job_id")
    if backup_id in (None, "") and job in (None, ""):
        raise param_error("backup_id")
    for b in pb.backups_at(st, st.t):
        if (backup_id not in (None, "") and b.key == str(backup_id)) or \
                (backup_id in (None, "") and _job_of(st, b) == str(job)):
            return b
    raise u.no_record()


def backup_detail(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    b = _find_backup(st, typed)
    node = ids(st).node_by_name(primary_name(st))
    volume = hex32("volume", ids(st).seed, node.node_id)
    return {"instance_id": ids(st).instance_id, "status": STATUS[b.status_at(st.t)],
            "backup_node_infos": [{"node_id": node.node_id, "volumes": [{"extra_iaas_id": volume}]}]}


def restore_detail(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    """世界里没有恢复任务:按工作流查不到,回 404 资源不存在。"""
    u.check_instance(st, typed.get("instance_id"))
    raise u.no_record()


API_PROJECTORS = {
    "api.gaussdb.backup.list": backup_list,
    "api.gaussdb.backup.differential_list": differential_list,
    "api.gaussdb.backup.policy": gaussdb_policy,
    "api.gaussdb.backup.config": gaussdb_config,
    "api.gaussdb.backup.restore_windows": restore_windows,
    "api.tpops.backup.list": backup_list,
    "api.tpops.backup.differential_list": differential_list,
    "api.tpops.backup.policy": tpops_policy,
    "api.tpops.backup.config": tpops_config,
    "api.tpops.backup.restore_windows": restore_windows,
    "api.tpops.backup.archive_path": archive_path,
    "api.tpops.backup.detail": backup_detail,
    "api.tpops.backup.restore_detail": restore_detail,
}
