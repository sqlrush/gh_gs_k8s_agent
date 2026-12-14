"""平台自带巡检的已有结论(巡检镜像设计 §3.2 ③、§4.4 第 22 行):**作为参考,不直接采信** —— 平台检查项的口径
和我们的判级规则不同,它说异常的项要用库内证据复核,它说正常的也不能替代我们的检查。

记录 id 是平台各自的:GaussDB 管理面的记录只能用它自己的「巡检项执行详情」去查,TPOPS 同理,所以详情跟着记录走,
不单独按 G → T 的顺序换平台。
"""
from __future__ import annotations

import dataclasses
from typing import Any, Dict, List, Mapping, Optional

from . import apis, clock as _clock, flatten, instance
from .result import MgmtResult
from .session import MgmtSession

DEFAULT_HOURS = 24 * 7
PAGE_SIZE = 50
_ITEMS_FOR = {apis.G_INSPECTIONS: apis.G_INSPECTION_ITEMS, apis.T_INSPECTIONS: apis.T_INSPECTION_ITEMS}
_NORMAL = frozenset({"normal", "success", "succeeded", "pass", "passed", "正常", "成功", "通过"})


def _join(*notes: str) -> str:
    return ";".join(n for n in notes if n)


def _record_row(s: MgmtSession, r: Mapping[str, Any]) -> Dict[str, Any]:
    return {"record_id": r.get("record_id"), "task_name": r.get("task_name"), "instance_id": r.get("instance_id"),
            "start_time": _clock.to_db(r.get("start_time"), s.clock, seconds=True), "status": r.get("status"),
            "abnormal_count": flatten.num(r.get("abnormal_count")), "failed_count": flatten.num(r.get("failed_count"))}


def platform_inspections(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None,
                         **kw: Any) -> MgmtResult:
    """时间窗内平台对本实例做过的巡检:先 api.gaussdb.inspection.records,没开通用 api.tpops.inspection.records。
    缺省最近 DEFAULT_HOURS 小时(本地按巡检开始时间筛,两个平台的时间条件写法不同,不往平台传)。

    rows 按开始时间倒序:record_id(查检查项详情用)、task_name、instance_id、start_time(数据库时钟)、status(执行状态)、
    abnormal_count(异常项数)、failed_count(执行失败项数)。"""
    api, info, fail = instance.target(s, *apis.PREFER["inspections"])
    if fail is not None:
        return fail
    win, bad = s.window_or_fail(api, start, end, DEFAULT_HOURS)
    if bad is not None:
        return bad
    res = s.fetch(api, {"instance_name": info.name or None, "offset": 0, "limit": PAGE_SIZE})
    if not res.ok:
        return s.settle(res)
    items = flatten.records(res.raw, "records")
    mine = [r for r in items if str(r.get("instance_id") or info.instance_id) == info.instance_id]
    rows = [_record_row(s, r) for r in mine]
    kept = sorted((r for r in rows if win.contains(r["start_time"])), key=lambda r: r["start_time"], reverse=True)
    return s.finish(res, kept, _join(win.note, flatten.window_note(len(items), len(kept), "本实例时间窗内的")))


def _item_row(record_id: str, r: Mapping[str, Any]) -> Dict[str, Any]:
    status = r.get("status")
    return {"record_id": record_id, "item": r.get("name"), "category": r.get("inspection_category"),
            "status": status, "normal": str(status or "").strip().lower() in _NORMAL if status else None,
            "result": flatten.text(flatten.first(r, "inspection_result", "inspecticon_result")),
            "possible_causes": flatten.text(r.get("possible_causes")),
            "suggestions": flatten.text(r.get("suggestions")),
            "indicators": flatten.cell(r.get("indicators"))}


def _latest(s: MgmtSession, start: Optional[str], end: Optional[str]):
    """没给 record_id:取时间窗内最近一次巡检,详情用同一平台的接口。返回 (api, record_id, 结果);
    结果非空表示没得查(巡检记录没取到,或时间窗内平台没巡检过),已记账。"""
    latest = platform_inspections(s, start, end)
    api = _ITEMS_FOR.get(latest.api, apis.PREFER["inspection_items"][0])
    if not latest.ok:
        return api, "", s.fail(api, latest.status, "巡检记录没取到,检查项详情没法查(%s)" % latest.note)
    if not latest.rows:
        empty = latest.with_rows((), "时间窗内平台没有对本实例做过巡检,没有检查项可看", api=api)
        return api, "", s.settle(dataclasses.replace(empty, source=s.source(api), raw=None))
    if not s.pick(api):
        return api, "", s.not_enabled(api)
    return api, str(latest.rows[0]["record_id"]), None


def platform_inspection_items(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, *,
                              record_id: Optional[str] = None, **kw: Any) -> MgmtResult:
    """一次平台巡检的各检查项结论:先 api.gaussdb.inspection.item_results,没开通用 api.tpops.inspection.item_results。
    record_id 不给时取 platform_inspections 时间窗内最近一次,并用同一平台的详情接口(记录 id 不跨平台)。

    rows 一个检查项一行,不正常的排前面:record_id、item(检查项名)、category、status(平台原值)、
    normal(状态是否为正常 / 成功;认不出为 False)、result(巡检结果)、possible_causes、suggestions、
    indicators(关键指标,压成「k=v, k=v; …」一格)。"""
    if record_id:
        api, _info, fail = instance.target(s, *apis.PREFER["inspection_items"])
        rid = str(record_id)
    else:
        api, rid, fail = _latest(s, start, end)
    if fail is not None:
        return fail
    res = s.fetch(api, {"record_id": rid})
    if not res.ok:
        return s.settle(res)
    rows = [_item_row(rid, r) for r in flatten.records(res.raw, "inspection_results")]
    rows.sort(key=lambda r: 1 if r["normal"] else 0)
    return s.finish(res, rows)


__all__: List[str] = ["platform_inspections", "platform_inspection_items"]
