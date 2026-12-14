"""管控 API 投影器:SQL 管控——SQL Patch、执行计划绑定、SQL 限流。世界里没有人建过 Patch、绑定计划或限流任务,
这几类接口回文档形态的「正常、空」;SQL 模板列表(建限流任务时选的模板)取库内语句级累计,与 TopSql 同一批语句。

  api.gaussdb.sql_patch.list              GET  /gaussdb/v3/{project_id}/instances/{id}/sql-patch
  api.tpops.sql_patch.list                GET  /gaussdb/v3/instances/{id}/sql-patch
  api.gaussdb.sql_patch.filtered_list     POST /gaussdb/v3/{project_id}/instances/{id}/list-sql-patch
  api.gaussdb.sql_patch.auto_abort_config GET  /gaussdb/v3/{project_id}/instances/{id}/config-abort-patch
  api.gaussdb.plan.bindings               POST /gaussdb/v3/{project_id}/instances/{id}/sql/{node_id}/plans/query
  api.gaussdb.sql_limit.tasks             GET  /gaussdb/v3/{project_id}/instances/{id}/limit-task-list
  api.tpops.sql_limit.tasks               GET  /gaussdb/v3/instances/{id}/limit-task-list
  api.gaussdb.sql_limit.templates         GET  /gaussdb/v3/{project_id}/instances/{id}/list-node-limit-sql-model
  api.tpops.sql_limit.templates           GET  /gaussdb/v3/instances/{id}/list-node-limit-sql-model

口径与假设(字段照 hw-api-catalog 的 response_fields 与两份 API 参考的响应示例):
  - 实例 ID 不是本实例 → 404 DBS.200002;节点 ID 认不出 → 400 参数错误;sql_id 为空 → 400 参数错误。
  - SQL Patch 查询(两家):世界里没有 SQL Patch(库内 gs_sql_patch 同样为空),回空对象 {}——表示该语句没有 Patch;
    sql_id 照文档可以是 unique_sql_id 或 SQL HASH,不限数字。
  - SQL Patch 列表:total 0、sql_patch_infos [];offset / limit 照常校验(offset ≥ 0,limit 1–100)。
  - 自动阻断补丁配置:没有开启,auto_create_abort_patch_state 为 off,策略为空列表。
  - 执行计划绑定:没有绑定过计划(SPM 基线为空),total 0;page_size 1–100、offset ≥ 0(文档示例 offset 为 0)。
  - 限流任务(两家):没有限流任务,limit_task_list []、total_count 0,另照示例回 limit / offset;offset ≥ 0、limit 1–100。
  - SQL 模板列表:该节点实例启动以来执行过的语句(platform_sql.top_sql 从实例启动到此刻的累计,与 TopSql、库内
    dbe_perf.statement 同一批 unique_sql_id),按总耗时从高到低;sql_model 是归一化后的语句文本,按包含过滤;
    offset 从 0 起、limit 默认 10(1–100),回 total_count / limit / offset;节点 DN 异常时平台采不到,回空列表。
    文档示例的列表键名是 list,字段表与登记的 keep 是 node_limit_sql_model_list,以字段表为准。
同一世界、同一参数、同一时刻结果确定,与调用方连在哪个实例上无关。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping

from ...api_platform import param_error
from ..model import platform_nodes as pn
from ..model import platform_sql as ps
from . import _api_util as u

AUTO_ABORT_OFF = "off"
DEFAULT_OFFSET = 0
DEFAULT_LIMIT = 10


# -- 共用 -----------------------------------------------------------------------------

def _sql_key(typed: Mapping[str, Any]) -> str:
    """sql_id(unique_sql_id 或 SQL HASH),不能为空。"""
    text = str(typed.get("sql_id") or "").strip()
    if not text:
        raise param_error("sql_id")
    return text


def _paged(items: List[Any], typed: Mapping[str, Any]) -> Dict[str, Any]:
    """offset 从 0 起的一页,另回 limit / offset 实际取值(page 已校验过,这里取整不会失败)。"""
    picked = u.page(items, typed)
    return {"items": picked, "limit": int(typed.get("limit", DEFAULT_LIMIT)),
            "offset": int(typed.get("offset", DEFAULT_OFFSET))}


# -- SQL Patch ------------------------------------------------------------------------

def sql_patch_list(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    u.node_of(st, typed.get("node_id"))
    _sql_key(typed)
    return {}


def gaussdb_sql_patch_filtered_list(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    picked = _paged([], typed)["items"]
    return {"total": 0, "sql_patch_infos": picked}


def gaussdb_sql_patch_auto_abort_config(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    return {"auto_create_abort_patch_state": AUTO_ABORT_OFF, "auto_patch_strategies": []}


# -- 执行计划绑定 -------------------------------------------------------------------------

def _count(value: Any, key: str, low: int) -> int:
    """字符串型的非负整数参数(文档里 page_size / offset 是字符串)。"""
    text = str(value).strip()
    if not text.isdigit() or int(text) < low:
        raise param_error(key)
    return int(text)


def gaussdb_plan_bindings(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    u.node_of(st, typed.get("node_id"))
    _sql_key(typed)
    size = _count(typed.get("page_size", DEFAULT_LIMIT), "page_size", 1)
    if size > u.MAX_LIMIT:
        raise param_error("page_size")
    _count(typed.get("offset", DEFAULT_OFFSET), "offset", 0)
    return {"total": 0, "sql_plan_bind_state_list": []}


# -- SQL 限流 -------------------------------------------------------------------------

def sql_limit_tasks(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    paged = _paged([], typed)
    return {"limit_task_list": paged["items"], "total_count": 0, "limit": paged["limit"], "offset": paged["offset"]}


def _templates(st, node_name: str, pattern: Any) -> List[Dict[str, str]]:
    if not pn.node_view(st, node_name, st.t).healthy:
        return []
    ns = pn.node_state(st, node_name)
    rows = ps.top_sql(st, ns.instance_start, st.t, (node_name,))
    wanted = "" if pattern in (None, "") else str(pattern).lower()
    return [{"sql_id": str(r.sql_id), "sql_model": r.query} for r in rows if wanted in r.query.lower()]


def sql_limit_templates(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    node = u.node_of(st, typed.get("node_id"))
    items = _templates(st, node.node_name, typed.get("sql_model"))
    paged = _paged(items, typed)
    return {"node_limit_sql_model_list": paged["items"], "total_count": len(items),
            "limit": paged["limit"], "offset": paged["offset"]}


API_PROJECTORS = {
    "api.gaussdb.sql_patch.list": sql_patch_list,
    "api.tpops.sql_patch.list": sql_patch_list,
    "api.gaussdb.sql_patch.filtered_list": gaussdb_sql_patch_filtered_list,
    "api.gaussdb.sql_patch.auto_abort_config": gaussdb_sql_patch_auto_abort_config,
    "api.gaussdb.plan.bindings": gaussdb_plan_bindings,
    "api.gaussdb.sql_limit.tasks": sql_limit_tasks,
    "api.tpops.sql_limit.tasks": sql_limit_tasks,
    "api.gaussdb.sql_limit.templates": sql_limit_templates,
    "api.tpops.sql_limit.templates": sql_limit_templates,
}
