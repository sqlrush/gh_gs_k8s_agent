"""变化槽(⑤):故障前后平台上做过什么 —— 任务、操作日志、参数修改历史、参数差异(巡检镜像设计 §3.2、§4.4 第 13–16 行)。

这几类记录的共同点:平台接口按「全平台」返回,本实例的要在本地筛(任务看 instance_info.instance_id,操作日志看
resource_id / resource_name);筛掉多少写进 note,读的人知道「没有」是「本实例没有」而不是「平台没返回」。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from ..grmp.errors import BAD_PARAMS
from . import apis, clock as _clock, config_lookup, flatten, instance
from .result import MgmtResult
from .session import MgmtSession

DEFAULT_HOURS = 24
PARAM_HISTORY_HOURS = 24 * 7     # 参数改动常在故障前几天,缺省看一周
PAGE_SIZE = 100


def _join(*notes: str) -> str:
    return ";".join(n for n in notes if n)


def tasks(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, *,
          status: Optional[str] = None, name: Optional[str] = None, **kw: Any) -> MgmtResult:
    """时间窗内本实例的平台任务(变更、重启、扩容、备份等;api.gaussdb.task.list,只有 GaussDB 管理面有)。
    缺省最近 DEFAULT_HOURS 小时,超过登记上限(168 小时)截断。status / name 原样传给平台过滤。

    rows 按创建时间倒序:job_id、name、instance_id、status、progress_pct(进度,百分数)、created_at、ended_at
    (数据库时钟)、fail_reason。"""
    api, info, fail = instance.target(s, apis.G_TASKS)
    if fail is not None:
        return fail
    win, bad = s.window_or_fail(api, start, end, DEFAULT_HOURS)
    if bad is not None:
        return bad
    res = s.fetch(api, {"start_time": _clock.db_to_ms(win.start, s.clock), "end_time": _clock.db_to_ms(win.end, s.clock),
                        "status": status, "name": name, "offset": 0, "limit": PAGE_SIZE})
    if not res.ok:
        return s.settle(res)
    items = flatten.records(res.raw, "tasks")
    mine = [t for t in items if str(flatten.get(t, "instance_info.instance_id") or "") == info.instance_id]
    rows = [{"job_id": t.get("job_id"), "name": t.get("name"), "instance_id": info.instance_id,
             "status": t.get("status"), "progress_pct": flatten.num(t.get("process")),
             "created_at": _clock.to_db(t.get("created_at"), s.clock),
             "ended_at": _clock.to_db(t.get("ended_at"), s.clock), "fail_reason": t.get("fail_reason")} for t in mine]
    rows.sort(key=lambda r: r["created_at"] or "", reverse=True)
    return s.finish(res, rows, _join(win.note, flatten.window_note(len(items), len(rows), "属于本实例的")))


def _mine(trace: Mapping[str, Any], info: instance.InstanceInfo) -> bool:
    rid, rname = str(trace.get("resource_id") or ""), str(trace.get("resource_name") or "")
    return rid == info.instance_id or (bool(info.name) and rname == info.name)


def operations(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, **kw: Any) -> MgmtResult:
    """时间窗内平台上对本实例的操作留痕(api.tpops.audit.operations,TPOPS 25.1.32 才有,现场版本没有时为未开通)。
    缺省最近 DEFAULT_HOURS 小时,超过登记上限(168 小时)截断;按 resource_id / resource_name 筛本实例。

    rows 按发生时间倒序:occur_time(数据库时钟)、user_name、trace_name(操作名)、trace_rating(操作结果)、
    resource_type、resource_id、resource_name、message(错误信息)。"""
    api, info, fail = instance.target(s, apis.T_OPERATIONS)
    if fail is not None:
        return fail
    win, bad = s.window_or_fail(api, start, end, DEFAULT_HOURS)
    if bad is not None:
        return bad
    res = s.fetch(api, {"start_time": _clock.db_to_iso_utc(win.start, s.clock),
                        "end_time": _clock.db_to_iso_utc(win.end, s.clock), "offset": 0, "limit": PAGE_SIZE})
    if not res.ok:
        return s.settle(res)
    items = flatten.records(res.raw, "traces")
    rows = [{"occur_time": _clock.to_db(t.get("occur_time"), s.clock), "user_name": t.get("user_name"),
             "trace_name": t.get("trace_name"), "trace_rating": t.get("trace_rating"),
             "resource_type": t.get("resource_type"), "resource_id": t.get("resource_id"),
             "resource_name": t.get("resource_name"), "message": flatten.text(t.get("message"))}
            for t in items if _mine(t, info)]
    rows.sort(key=lambda r: r["occur_time"] or "", reverse=True)
    return s.finish(res, rows, _join(win.note, flatten.window_note(len(items), len(rows), "与本实例相关的")))


def param_history(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, *,
                  config_id: Optional[str] = None, **kw: Any) -> MgmtResult:
    """时间窗内参数模板的修改历史(api.gaussdb.config.change_history,只有 GaussDB 管理面有):把旧值、新值、修改时间
    和故障起点对齐。缺省最近 PARAM_HISTORY_HOURS 小时(本地按修改时间筛,平台接口不收时间条件)。

    要参数模板 id:不传 config_id 时自动找(config_lookup.py:实例列表的 configuration_id → 模板列表里「<实例名>-params」
    → 模板应用记录);找不到记卡住那一步的状态,note 写明查了什么,不猜模板。note 里写模板 id 从哪来。
    rows 按修改时间倒序:parameter_name、old_value、new_value、update_result(修改状态)、updated_at(数据库时钟)、
    config_id。"""
    api, info, fail = instance.target(s, apis.G_PARAM_HISTORY)
    if fail is not None:
        return fail
    given = str(config_id or "").strip()
    ref = config_lookup.ConfigRef(given, "调用方指定") if given else config_lookup.find(s, info)
    if not ref.config_id:
        return s.fail(api, ref.status or BAD_PARAMS, "参数修改历史这次没查:取不到本实例参数模板的 id(%s)" % ref.note)
    template = ref.config_id
    win, bad = s.window_or_fail(api, start, end, PARAM_HISTORY_HOURS)
    if bad is not None:
        return bad
    res = s.fetch(api, {"config_id": template, "offset": 0, "limit": PAGE_SIZE})
    if not res.ok:
        return s.settle(res)
    items = flatten.records(res.raw, "histories")
    rows = [{"parameter_name": h.get("parameter_name"), "old_value": h.get("old_value"),
             "new_value": h.get("new_value"), "update_result": h.get("update_result"),
             "updated_at": _clock.to_db(h.get("updated_at"), s.clock), "config_id": template} for h in items]
    kept = sorted((r for r in rows if win.contains(r["updated_at"])), key=lambda r: r["updated_at"], reverse=True)
    return s.finish(res, kept, _join(win.note, "参数模板 id 取自%s" % ref.how,
                                     flatten.window_note(len(rows), len(kept), "时间窗内的")))


def param_diff(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, **kw: Any) -> MgmtResult:
    """内核实际生效值与管理面展示值不一致的参数(api.gaussdb.config.instance_difference,只有 GaussDB 管理面有)。
    start / end 不用。

    rows 一个参数一行:name、instance_value(实例实际应用的值)、platform_value(管理面展示的值)、
    same(两者字面是否相同;平台列出的通常都不同)。"""
    api, info, fail = instance.target(s, apis.G_PARAM_DIFF)
    if fail is not None:
        return fail
    res = s.fetch(api, {"instance_id": info.instance_id})
    if not res.ok:
        return s.settle(res)
    rows = [_diff_row(d) for d in flatten.records(res.raw, "differences")]
    return s.finish(res, rows)


def _diff_row(d: Mapping[str, Any]) -> Dict[str, Any]:
    inst, plat = d.get("instance_value"), d.get("platform_value")
    return {"name": d.get("name"), "instance_value": inst, "platform_value": plat,
            "same": None if inst is None or plat is None else str(inst).strip() == str(plat).strip()}


__all__: List[str] = ["tasks", "operations", "param_history", "param_diff"]
