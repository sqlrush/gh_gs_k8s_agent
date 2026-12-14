"""管控 API 投影器:任务中心、操作日志、租户。数据取 model/platform_changes(任务、操作日志)与平台节点模型。

  api.gaussdb.task.list  GET  /gaussdb/v3/{project_id}/tasks  GaussDB API 参考 24.7.30.10 §4.21.2 查询任务列表
  api.gaussdb.job.detail  GET  /gaussdb/v3/{project_id}/jobs?id=  GaussDB API 参考 24.7.30.10 §4.21.1 获取任务信息
  api.tpops.job.status  GET  /rds/v3/jobs?id=  TPOPS API 参考 24.7.30.10 §4.17.1 通过 JobID 查询任务状态
  api.tpops.audit.operations  POST /v3/operation-traces  TPOPS API 参考 25.1.32 §4.19.1 查询操作日志
  api.gaussdb.tenant.list  POST /gaussdb/v3/{project_id}/instances/{instance_id}/pdb-info  §4.18.5 查询租户列表
  api.gaussdb.tenant.config  GET  /gaussdb/v3.1/{project_id}/instances/{instance_id}/pdbs/{pdb_id}/configurations
                                                                            §4.18.7 查询租户的参数列表

口径:
  - 任务 = platform_changes.tasks_at(剧本 platform.tasks + 由备份记录派生的备份任务),新的在前;状态 Running / Completed /
    Failed,进度照模型(完成 "100"、失败 ""、进行中按已用时长估);created_at / ended_at 照文档字段表(「yyyy-mm-ddThh:mm:ssZ,
    Z 指时区偏移,北京时间显示为 +0800」)与响应示例写成带 +0800 的串,未结束的 ended_at 为 null;没有失败原因的 fail_reason
    为 null;TPOPS 任务状态的 created / ended 照响应示例是毫秒时间戳。
  - 任务列表:status 只认三种状态(其余回参数错误);name 按平台任务名过滤(以 * 开头按包含);start_time / end_time 是毫秒
    时间戳,按任务创建时刻过滤,都不给取最近 30 天(文档:最多查询最近一个月);offset 是从 0 起的条数偏移,limit 默认 100(1–100)。
  - 任务按 ID 查不到:回 404 DBS.280011 资源不存在(_api_util 的统一口径;GaussDB 错误码表另有 400 DBS.200543「任务不存在」)。
  - 实例状态(任务里的 instance_info.instance_status):平台实例状态的小写写法,ACTIVE → normal(与容灾关系里的写法一致)。
  - 操作日志 = platform_changes.operations_at,occur_time 照响应示例是带 Z 的 UTC 串;请求的 start_time / end_time 是 UTC 的
    "yyyy-mm-ddThh:mm:ssZ"(请求示例里写成 "...Z+0800" 的也认,按 UTC),都不给取最近 7 天(登记的最大时间窗);
    resource_type / trace_name / trace_rating / user_name / source_ip 按相等过滤,resource_name 以 * 开头按包含;
    sort_key 默认 occur_time、sort_dir 默认 desc(请求示例把两者写反了,照样认);offset 条数偏移,limit 默认 10(1–100);
    trace_type 照示例为 ApiCall,service_type 为 GaussDB;成功的 code 200、message null,失败的 code 400、message 为失败原因;
    user_id 与「登录」类操作的 resource_id 同源(按用户名派生)。
  - 租户:世界里是集中式实例,没有多租户(PDB)。租户列表回空(total_count 0);按 pdb_id 查租户参数回平台报错
    400 DBS.6013084「租户不存在。」(GaussDB API 参考 24.7.30.10 错误码表 Tenant not found)——有意为之。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ...api_platform import ApiPlatformError, param_error
from ..model import platform_backup as pb
from ..model import platform_changes as pc
from ..model import platform_nodes as pn
from ..model import platform_time as pt
from ..model.platform_ids import hex32
from . import _api_util as u

TASK_STATUSES = (pc.RUNNING, pc.COMPLETED, pc.FAILED)
TASK_DEFAULT_SPAN = 30 * u.DAY
TASK_DEFAULT_LIMIT = 100
INSTANCE_STATUS = {pn.INSTANCE_ACTIVE: "normal", pn.INSTANCE_ABNORMAL: "abnormal", pn.INSTANCE_BACKING_UP: "backup"}
AUDIT_DEFAULT_SPAN = 7 * u.DAY
AUDIT_DEFAULT_LIMIT = 10
SERVICE_TYPE = "GaussDB"
TRACE_TYPE = "ApiCall"
TRACE_RATINGS = ("normal", "warning")
CODE_OK, CODE_FAILED = 200, 400
FAILED_MESSAGE = "操作失败。"
SORT_FIELDS = ("occur_time", "user_name", "trace_name", "trace_rating", "resource_type", "resource_name", "source_ip")
SORT_DIRS = ("asc", "desc")
AUDIT_EXACT_FILTERS = ("resource_type", "trace_name", "trace_rating", "user_name", "source_ip")
NO_TENANT = (400, "DBS.6013084", "租户不存在。")
_Z_WITH_OFFSET = re.compile(r"^(.*Z)\s*[+-]\d{2}:?\d{2}$")


# -- 任务 ------------------------------------------------------------------------------

def _instance_status(st) -> str:
    backing_up = pb.running_full(st, st.t) is not None
    return INSTANCE_STATUS.get(pn.instance_status(st, st.t, backing_up), "normal")


def _time_or_none(st, at: Optional[float], fmt) -> Any:
    return fmt(st, at) if at is not None else None


def _task_item(st, task: pc.Task, status: str) -> Dict[str, Any]:
    ids = pn.ids(st)
    return {
        "instance_info": {"instance_id": ids.instance_id, "instance_name": ids.instance_name,
                          "instance_status": status},
        "job_id": task.job_id, "name": task.name, "status": task.status_at(st.t), "process": task.progress_at(st.t),
        "created_at": pt.iso_offset(st, task.start),
        "ended_at": _time_or_none(st, task.ended_at(st.t), pt.iso_offset),
        "fail_reason": task.fail_reason or None,
    }


def _task_filter(st, typed: Mapping[str, Any]) -> List[pc.Task]:
    status = typed.get("status")
    if status not in (None, "") and str(status) not in TASK_STATUSES:
        raise param_error("status")
    a, b = u.window(st, typed, default_span=TASK_DEFAULT_SPAN)
    return [x for x in pc.tasks_at(st, st.t)
            if u.in_window(x.start, a, b) and u.text_match(x.name, typed.get("name"))
            and (status in (None, "") or x.status_at(st.t) == str(status))]


def task_list(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    hits = _task_filter(st, typed)
    shown = u.page(hits, typed, default_limit=TASK_DEFAULT_LIMIT)
    status = _instance_status(st)
    return {"tasks": [_task_item(st, x, status) for x in shown], "total_count": len(hits)}


def _find_task(st, typed: Mapping[str, Any]) -> pc.Task:
    job = typed.get("id")
    if job in (None, ""):
        raise param_error("id")
    hit = next((x for x in pc.tasks_at(st, st.t) if x.job_id == str(job)), None)
    if hit is None:
        raise u.no_record()
    return hit


def job_detail(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    task = _find_task(st, typed)
    ids = pn.ids(st)
    return {"job": {
        "id": task.job_id, "name": task.name, "status": task.status_at(st.t),
        "created": pt.iso_offset(st, task.start), "ended": _time_or_none(st, task.ended_at(st.t), pt.iso_offset),
        "progress": task.progress_at(st.t), "instance": {"id": ids.instance_id, "name": ids.instance_name},
        "fail_reason": task.fail_reason or None,
    }}


def job_status(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    task = _find_task(st, typed)
    return {"job": {
        "id": task.job_id, "name": task.name, "status": task.status_at(st.t),
        "created": pt.epoch_ms(st, task.start), "ended": _time_or_none(st, task.ended_at(st.t), pt.epoch_ms),
        "progress": task.progress_at(st.t), "instance_id": pn.ids(st).instance_id,
        "fail_reason": task.fail_reason or None,
    }}


# -- 操作日志 ---------------------------------------------------------------------------

def _trace(st, op: pc.Operation) -> Dict[str, Any]:
    ok = op.rating == TRACE_RATINGS[0]
    return {
        "occur_time": pt.iso_z(st, op.at), "service_type": SERVICE_TYPE, "source_ip": op.source_ip,
        "resource_type": op.resource_type, "resource_id": op.resource_id, "resource_name": op.resource_name,
        "user_id": hex32("user", pn.ids(st).seed, op.user), "user_name": op.user,
        "trace_name": op.trace_name, "trace_rating": op.rating, "trace_type": TRACE_TYPE,
        "code": CODE_OK if ok else CODE_FAILED,
        "message": (op.message or None) if ok else (op.message or FAILED_MESSAGE),
        "location_info": None,
    }


def _utc_text(value: Any) -> Any:
    """请求示例里的 "2024-12-11T03:56:31Z+0800":文档写明是 UTC,去掉多出来的偏移。"""
    hit = _Z_WITH_OFFSET.match(str(value)) if isinstance(value, str) else None
    return hit.group(1) if hit else value


def _audit_window(st, typed: Mapping[str, Any]) -> Tuple[float, float]:
    cleaned = {k: _utc_text(typed.get(k)) for k in ("start_time", "end_time") if k in typed}
    return u.window(st, cleaned, default_span=AUDIT_DEFAULT_SPAN)


def _sort_spec(typed: Mapping[str, Any]) -> Tuple[str, bool]:
    key = str(typed.get("sort_key") or SORT_FIELDS[0]).lower()
    direction = str(typed.get("sort_dir") or SORT_DIRS[1]).lower()
    if key in SORT_DIRS and direction in SORT_FIELDS:          # 请求示例里两者写反了
        key, direction = direction, key
    if key not in SORT_FIELDS:
        raise param_error("sort_key")
    if direction not in SORT_DIRS:
        raise param_error("sort_dir")
    return key, direction == SORT_DIRS[1]


def _trace_hit(item: Mapping[str, Any], typed: Mapping[str, Any]) -> bool:
    for key in AUDIT_EXACT_FILTERS:
        want = typed.get(key)
        if want not in (None, "") and str(item[key]) != str(want):
            return False
    return u.text_match(str(item["resource_name"]), typed.get("resource_name"))


def audit_operations(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    rating = typed.get("trace_rating")
    if rating not in (None, "") and str(rating) not in TRACE_RATINGS:
        raise param_error("trace_rating")
    a, b = _audit_window(st, typed)
    key, desc = _sort_spec(typed)
    items = [_trace(st, op) for op in pc.operations_at(st, st.t) if u.in_window(op.at, a, b)]
    hits = [it for it in items if _trace_hit(it, typed)]
    ordered = sorted(hits, key=lambda it: (str(it[key]), it["occur_time"]), reverse=desc)
    return {"total_count": len(ordered), "traces": u.page(ordered, typed, default_limit=AUDIT_DEFAULT_LIMIT)}


# -- 租户 ------------------------------------------------------------------------------

def tenant_list(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    """集中式实例没有租户:回空列表(分页参数照样校验)。"""
    u.check_instance(st, typed.get("instance_id"))
    return {"total_count": 0, "pdb_infos": u.page([], typed)}


def tenant_config(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    """集中式实例没有租户:任何 pdb_id 都查不到,回 400 DBS.6013084 租户不存在。"""
    u.check_instance(st, typed.get("instance_id"))
    if typed.get("pdb_id") in (None, ""):
        raise param_error("pdb_id")
    raise ApiPlatformError(*NO_TENANT)


API_PROJECTORS = {
    "api.gaussdb.task.list": task_list,
    "api.gaussdb.job.detail": job_detail,
    "api.tpops.job.status": job_status,
    "api.tpops.audit.operations": audit_operations,
    "api.gaussdb.tenant.list": tenant_list,
    "api.gaussdb.tenant.config": tenant_config,
}
