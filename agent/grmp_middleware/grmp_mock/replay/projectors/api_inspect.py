"""管控 API 投影器:平台自带巡检。数据全部取 model/platform_inspect(巡检项常量表、巡检记录与逐项结果、任务 ID)
与 model/platform_metrics(关键指标的取值)。

  api.gaussdb.inspection.records        POST /gaussdb/v3/{project_id}/inspections/records          查询巡检记录
  api.gaussdb.inspection.item_results   GET  /gaussdb/v3/{project_id}/inspections/records/{record_id}
  api.gaussdb.inspection.result_stats   GET  /gaussdb/v3/{project_id}/inspections/records/{record_id}/statistic
  api.tpops.inspection.records / item_results / result_stats     TPOPS 同名接口(路径无项目 ID)
  api.tpops.inspection.items            GET  /gaussdb/v3/inspections/items                         巡检项列表
  api.tpops.inspection.scenes           GET  /gaussdb/v3/inspections/scenes                        巡检场景(模板)列表
  api.tpops.inspection.tasks            GET  /gaussdb/v3/inspections                               巡检任务列表
  api.tpops.inspection.task_detail      GET  /gaussdb/v3/inspections/{inspection_id}               巡检任务明细

口径(字段照 hw-api-catalog 的 response_fields 与两份 API 参考的响应示例):
  - 巡检记录:每次巡检一条,status completed、progress "100"、周期巡检(periodic / daily);开始、结束为毫秒时间戳;
    记录 ID 按 ID 查不到回 404 资源不存在;按开始时刻过滤时间窗(不给不过滤,只给一头另一头不限);新的在前;
    sort 认 start_time / end_time,order 认 desc / asc,别的回参数错误;
  - 逐项结果:状态 normal / abnormal / fail(模型里的 failed 照文档写 fail);巡检结果文字取模型;
    TPOPS 的字段表把巡检结果写成 inspecticon_result(拼写如此),响应示例是 inspection_result,两个都给;
    可能原因、优化建议按巡检项给(正常项为空串);有监控指标的巡检项给关键指标(按示例的形状,在线节点各一条,
    取巡检开始时刻那个采样点的值,max = min = average),没有指标的项为 null;
  - 统计:总数与 fail / abnormal / normal 与逐项结果一一对应,按类别再分一遍(类别顺序同巡检项表);
  - 巡检项 ID 为 UUID 形态,同一巡检项在巡检项列表、场景、任务明细里是同一个 ID;
  - 场景:一个默认场景 Health Check,含全部巡检项;
  - 任务:按巡检记录里的任务名各一条(统一环境只有 daily),周期每天执行;上次执行 = 最近一次巡检开始,
    下次执行 = 上次 + 1 天同一钟点;创建时刻取实例启动与第一次巡检里早的那个;此刻还没有巡检记录就没有任务;
    任务列表的时间过滤参数是 "2024/01/11 15:47:53" 写法(也认毫秒、ISO 串),不带时区按 UTC,起止都给才过滤;
    任务列表按上次执行排序,order 认 desc / asc;
  - 任务明细:按任务 ID 查,查不到回 404 资源不存在;巡检时间按示例写成带 +08:00 的串。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from ...api_platform import param_error
from ..model import platform_inspect as pi
from ..model import platform_metrics, platform_time as pt
from ..model.platform_metric_table import METRICS, resolve
from ..model.platform_nodes import GAUSSDB, TPOPS, ids, nodes, uuid_of
from . import _api_util as u

STATUS_OUT = {pi.NORMAL: "normal", pi.ABNORMAL: "abnormal", pi.FAILED: "fail"}
RECORD_STATUS = "completed"
PROGRESS_DONE = "100"
POLICY_PERIODIC = "periodic"
SCOPE_DAILY = "daily"
PERIOD_DAILY = "daily"
SCENE_NAME = "Health Check"
SORT_KEYS = ("start_time", "end_time")
ORDERS = ("desc", "asc")
LOCAL_OFFSET_TEXT = "+08:00"
GENERIC_ADVICE = ("1.巡检项检查不通过,原因见巡检结果。", "1.按巡检结果排查对应对象并处理。")
FAILED_ADVICE = ("1.巡检项执行超时或采集失败。", "1.稍后重新执行巡检;仍失败时检查节点与采集链路。")

# 巡检项 → (可能原因, 优化建议);检查不通过时给出。
ADVICE: Mapping[str, Tuple[str, str]] = {
    "os_cpu_usage": ("1.用户运行的进程过多 2.有程序处于死循环状态 3.SQL执行计划不优导致大量计算。",
                     "1.查看各节点CPU占用高的进程并处理。2.结合业务分析高耗CPU的SQL并优化。3.必要时扩容CPU。"),
    "os_mem_usage": ("1.业务进程占用内存过多 2.数据库内存参数设置过大。", "1.排查占用内存高的进程。2.调整数据库内存参数或扩容内存。"),
    "os_disk_usage": ("1.业务数据增长 2.日志或归档文件堆积 3.临时文件过多。",
                      "1.清理无用数据与过期日志。2.检查归档与备份的清理策略。3.必要时扩容磁盘。"),
    "os_io_await": ("1.磁盘IO压力大 2.存在大量顺序扫描或大批量写入。", "1.排查IO高的SQL与后台任务。2.错峰执行批量任务。"),
    "instance_status": ("1.节点主机故障 2.数据库进程异常。", "1.查看节点与组件状态及告警。2.按故障节点排查主机与数据库进程。"),
    "db_conn_usage": ("1.业务连接数增长 2.存在连接泄漏或空闲连接未释放。", "1.排查空闲与长时间未释放的连接。2.合理设置连接池或调大最大连接数。"),
    "db_dynamic_mem": ("1.并发查询过多 2.存在消耗大量内存的SQL。", "1.排查内存占用高的会话与SQL。2.调整内存相关参数。"),
    "db_replication": ("1.主备网络带宽不足 2.主库写入量过大 3.备机回放慢或节点不在线。",
                       "1.检查主备网络与备机状态。2.排查主库大批量写入。"),
    "db_long_xact": ("1.业务事务未及时提交 2.存在长时间运行的SQL。", "1.排查长事务对应会话并与业务确认后处理。2.优化事务提交逻辑。"),
    "db_lock_wait": ("1.存在长时间持锁的事务 2.业务并发更新同一数据。", "1.定位持锁会话并处理。2.优化业务的加锁顺序与事务粒度。"),
    "db_buffer_hit": ("1.共享缓冲区偏小 2.存在大量全表扫描。", "1.排查全表扫描的SQL并优化。2.评估调大shared_buffers。"),
    "db_deadlock": ("1.业务并发事务加锁顺序不一致。", "1.排查死锁相关SQL,统一加锁顺序。"),
    "diag_slow_sql": ("1.SQL执行计划不优 2.缺少索引。", "1.对慢SQL做执行计划分析与索引优化。"),
    "diag_stats": ("1.表数据变化大但未及时收集统计信息。", "1.对相关表执行ANALYZE。"),
    "backup_status": ("1.备份期间实例或存储异常 2.备份空间不足。", "1.查看备份任务失败原因。2.处理后手动执行一次全量备份。"),
    "archive_status": ("1.归档目录空间不足 2.归档命令执行失败。", "1.检查归档目录空间与归档命令。"),
    "audit_obs_backup": ("1.未开启审计日志备份至OBS。", "1.按安全规范开启审计日志备份。"),
}

# 有监控指标的巡检项 → (关键指标名, 说明)。
INDICATOR_TEXT: Mapping[str, Tuple[str, str]] = {
    "os_cpu_usage": ("CPU用户使用率", "CPU处理器被用户程序占用的时间比例。"),
    "os_mem_usage": ("内存使用率", "节点已用内存占总内存的比例。"),
    "os_disk_usage": ("磁盘使用率", "数据盘已用空间占总空间的比例。"),
    "os_io_await": ("磁盘读时延", "磁盘每次读操作的平均耗时。"),
    "db_conn_usage": ("连接数使用率", "已用连接数占最大连接数的比例。"),
    "db_dynamic_mem": ("动态内存使用率", "已用动态内存占最大动态内存的比例。"),
    "db_replication": ("主备延迟", "备节点与主节点之间的日志延迟量。"),
    "db_long_xact": ("最长事务执行时长", "当前运行时间最长的事务已执行的时长。"),
    "db_lock_wait": ("等锁会话数", "正在等待锁的会话数量。"),
    "db_buffer_hit": ("缓冲区命中率", "读取数据页时命中共享缓冲区的比例。"),
    "db_deadlock": ("死锁次数", "采集周期内发生的死锁次数。"),
}


# -- 共用 ----------------------------------------------------------------------------------

def item_id(key: str) -> str:
    return uuid_of("inspection-item", key)


def _run_of(st, typed: Mapping[str, Any]) -> pi.Run:
    run = pi.find_run(st, st.t, str(typed.get("record_id") or ""))
    if run is None:
        raise u.no_record()
    return run


def _offset_text(st, t: float) -> str:
    return pt.real_local(st, t).strftime("%Y-%m-%dT%H:%M:%S") + LOCAL_OFFSET_TEXT


def _given(typed: Mapping[str, Any], key: str) -> bool:
    return typed.get(key) not in (None, "")


# -- 巡检记录 ----------------------------------------------------------------------------

def _record(st, run: pi.Run) -> Dict[str, Any]:
    return {
        "status": RECORD_STATUS, "progress": PROGRESS_DONE, "record_id": run.record_id,
        "instance_id": ids(st).instance_id, "instance_name": ids(st).instance_name,
        "inspection_policy": POLICY_PERIODIC, "inspection_scope": SCOPE_DAILY, "task_name": run.task,
        "start_time": pt.epoch_ms(st, run.start), "end_time": pt.epoch_ms(st, run.end),
        "total_count": len(run.results), "failed_count": run.count(pi.FAILED),
        "abnormal_count": run.count(pi.ABNORMAL), "normal_count": run.count(pi.NORMAL),
    }


def _names_ok(st, value: Any) -> bool:
    if value in (None, "", []):
        return True
    names = value if isinstance(value, (list, tuple)) else [value]
    return any(u.text_match(ids(st).instance_name, n) for n in names)


def _start_ok(st, typed: Mapping[str, Any], at: float) -> bool:
    if _given(typed, "start_time") and at < u.scene_time(st, typed["start_time"], "start_time"):
        return False
    return not (_given(typed, "end_time") and at > u.scene_time(st, typed["end_time"], "end_time"))


def _sorted_runs(runs: List[pi.Run], typed: Mapping[str, Any]) -> List[pi.Run]:
    sort = str(typed.get("sort") or SORT_KEYS[0]).lower()
    order = str(typed.get("order") or ORDERS[0]).lower()
    if sort not in SORT_KEYS:
        raise param_error("sort")
    if order not in ORDERS:
        raise param_error("order")
    key = (lambda r: r.start) if sort == "start_time" else (lambda r: r.end)
    return sorted(runs, key=key, reverse=order == "desc")


def records(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    picked = [r for r in pi.runs_at(st, st.t)
              if _names_ok(st, typed.get("instance_name")) and _start_ok(st, typed, r.start)
              and (not _given(typed, "task_name") or r.task == str(typed["task_name"]))
              and (not _given(typed, "status") or str(typed["status"]).lower() == RECORD_STATUS)]
    ordered = _sorted_runs(picked, typed)
    return {"records": [_record(st, r) for r in u.page(ordered, typed)], "total_count": len(ordered)}


# -- 逐项结果与统计 ------------------------------------------------------------------------

def _node_metric(st, node, metric: str, at: float, platform: str) -> Optional[Dict[str, Any]]:
    value = platform_metrics.value_at(st, node.name, metric, at)
    point = platform_metrics.last_point(st, node.name, metric, at)
    if value is None or point is None:
        return None
    v = u.round2(value)
    return {"ip": node.ids.data_ip, "name": node.ids.shown(platform), "max": v, "min": v, "average": v,
            "data": {"time": [pt.epoch_ms(st, point)], "metrics": [v]}}


def _indicators(st, item: pi.ItemDef, at: float, platform: str) -> Optional[List[Dict[str, Any]]]:
    if not item.metric or item.key not in INDICATOR_TEXT:
        return None
    per_node = [_node_metric(st, v, item.metric, at, platform) for v in nodes(st, at) if v.up]
    per_node = [m for m in per_node if m is not None]
    if not per_node:
        return None
    name, remarks = INDICATOR_TEXT[item.key]
    return [{"name": name, "unit": METRICS[resolve(item.metric)].unit, "node": None, "remarks": remarks,
             "metrics": per_node}]


def _advice(r: pi.ItemResult) -> Tuple[str, str]:
    if r.status == pi.NORMAL:
        return "", ""
    if r.status == pi.FAILED:
        return FAILED_ADVICE
    return ADVICE.get(r.item.key, GENERIC_ADVICE)


def _item_result(st, run: pi.Run, r: pi.ItemResult, tpops: bool) -> Dict[str, Any]:
    causes, suggestions = _advice(r)
    out = {"name": r.item.name, "item": r.item.key, "description": r.item.description,
           "inspection_category": r.item.category, "status": STATUS_OUT[r.status], "inspection_result": r.result}
    if tpops:
        out["inspecticon_result"] = r.result
    out.update({"possible_causes": causes, "suggestions": suggestions,
                "indicators": _indicators(st, r.item, run.start, TPOPS if tpops else GAUSSDB)})
    return out


def _item_results(st, typed: Mapping[str, Any], tpops: bool) -> Dict[str, Any]:
    run = _run_of(st, typed)
    return {"total_count": len(run.results), "instance_id": ids(st).instance_id,
            "start_time": pt.epoch_ms(st, run.start), "end_time": pt.epoch_ms(st, run.end),
            "inspection_results": [_item_result(st, run, r, tpops) for r in run.results]}


def gaussdb_item_results(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    return _item_results(st, typed, tpops=False)


def tpops_item_results(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    return _item_results(st, typed, tpops=True)


def _stats(results: Iterable[pi.ItemResult]) -> Dict[str, int]:
    rows = list(results)
    return {"total": len(rows), "fail": sum(1 for r in rows if r.status == pi.FAILED),
            "abnormal": sum(1 for r in rows if r.status == pi.ABNORMAL),
            "normal": sum(1 for r in rows if r.status == pi.NORMAL)}


def result_stats(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    run = _run_of(st, typed)
    per_category = [dict(_stats(r for r in run.results if r.item.category == c), name=c) for c in pi.categories(run)]
    return {"global_statistics": _stats(run.results), "category_statistics": per_category}


# -- 巡检项、场景 ----------------------------------------------------------------------------

def items(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    groups: List[Dict[str, Any]] = []
    for category in dict.fromkeys(i.category for i in pi.ITEMS):
        members = [{"id": item_id(i.key), "name": i.name, "description": i.description}
                   for i in pi.ITEMS if i.category == category]
        groups.append({"name": category, "items": members})
    return {"total_count": len(groups), "inspections": groups}


def scenes(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    scene = {"name": SCENE_NAME, "scene_id": uuid_of("inspection-scene", SCENE_NAME), "is_default": True,
             "item_ids": [item_id(i.key) for i in pi.ITEMS]}
    return {"total_count": 1, "scenes": [scene]}


# -- 巡检任务 ----------------------------------------------------------------------------

def _task_rows(st) -> List[Dict[str, Any]]:
    """每个任务名一条:(任务名、任务 ID、上次执行、首次执行),按上次执行新的在前。"""
    runs = pi.runs_at(st, st.t)
    out = []
    for task in dict.fromkeys(r.task for r in runs):
        mine = [r for r in runs if r.task == task]
        out.append({"task": task, "id": pi.task_id(st, task), "last": max(r.start for r in mine),
                    "first": min(r.start for r in mine), "last_run": max(mine, key=lambda r: r.start)})
    return out


def _created(st, row: Mapping[str, Any]) -> float:
    return min(st.model.doc.instance_start, row["first"])


def _task(st, row: Mapping[str, Any]) -> Dict[str, Any]:
    return {"id": row["id"], "scene": SCENE_NAME, "status": RECORD_STATUS, "inspection_name": row["task"],
            "inspection_scope": SCOPE_DAILY, "instance_names": ids(st).instance_name,
            "inspection_policy": POLICY_PERIODIC, "last_execute_time": pt.epoch_ms(st, row["last"]),
            "next_execute_time": pt.epoch_ms(st, row["last"] + u.DAY), "create_at": pt.epoch_ms(st, _created(st, row))}


def _slash_time(st, value: Any, key: str) -> float:
    """任务列表的时间参数:"2024/01/11 15:47:53"(不带时区按 UTC),也认毫秒与 ISO 串。"""
    return u.scene_time(st, str(value).replace("/", "-"), key)


def _range_ok(st, typed: Mapping[str, Any], prefix: str, at: float) -> bool:
    a_key, b_key = prefix + "_start", prefix + "_end"
    if not (_given(typed, a_key) and _given(typed, b_key)):
        return True
    a, b = _slash_time(st, typed[a_key], a_key), _slash_time(st, typed[b_key], b_key)
    return u.in_window(at, a, b)


def _task_ok(st, typed: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
    if not u.text_match(row["task"], typed.get("inspection_name")):
        return False
    if not _names_ok(st, typed.get("instance_name")):
        return False
    times = {"create_time": _created(st, row), "last_execute_time": row["last"],
             "next_execute_time": row["last"] + u.DAY}
    return all(_range_ok(st, typed, prefix, at) for prefix, at in times.items())


def tasks(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    rows = [row for row in _task_rows(st) if _task_ok(st, typed, row)]
    order = str(typed.get("order") or ORDERS[0]).lower()
    if order not in ORDERS:
        raise param_error("order")
    rows = sorted(rows, key=lambda row: row["last"], reverse=order == "desc")
    return {"total_count": len(rows), "inspections": [_task(st, row) for row in u.page(rows, typed)]}


def task_detail(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    wanted = str(typed.get("inspection_id") or "")
    row = next((r for r in _task_rows(st) if r["id"] == wanted), None)
    if row is None:
        raise u.no_record()
    return {"inspection_id": row["id"], "inspection_name": row["task"], "instance_ids": [ids(st).instance_id],
            "inspection_scope": SCOPE_DAILY, "inspection_policy": POLICY_PERIODIC, "inspection_period": PERIOD_DAILY,
            "inspection_day": None, "inspection_time": _offset_text(st, row["last"]),
            "item_ids": [item_id(r.item.key) for r in row["last_run"].results],
            "task_start_time": _offset_text(st, row["first"])}


API_PROJECTORS = {
    "api.gaussdb.inspection.records": records,
    "api.gaussdb.inspection.item_results": gaussdb_item_results,
    "api.gaussdb.inspection.result_stats": result_stats,
    "api.tpops.inspection.records": records,
    "api.tpops.inspection.item_results": tpops_item_results,
    "api.tpops.inspection.result_stats": result_stats,
    "api.tpops.inspection.items": items,
    "api.tpops.inspection.scenes": scenes,
    "api.tpops.inspection.tasks": tasks,
    "api.tpops.inspection.task_detail": task_detail,
}
