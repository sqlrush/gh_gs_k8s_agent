"""平台告警:L0 场景下最便宜、也最可靠的现象线索(巡检镜像设计 §3.3「任何一次巡检都会先看一眼平台告警」、§3.5 告警核实)。

告警接口(api.tpops.alarm.records)**不收时间条件,也不按实例过滤**(请求体里的 instance_id 只在查单条告警详情时
与 alarm_id 一起用)。所以这里分两次取(当前激活 / 已恢复或清理),再在本地按实例与时间窗筛:
- 激活的一律保留(它们就是「此刻」),历史告警只留 [首次, 最近] 与时间窗有交集的;
- 只留 instance_id 是本实例、或 node_id 是本实例节点的;筛掉的条数写进 note。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from . import apis, clock as _clock, flatten, instance
from .result import MgmtResult
from .session import MgmtSession
from .window import Window

DEFAULT_HOURS = 24
PAGE_SIZE = 100
SEVERITY_ORDER = {"critical": 0, "major": 1, "minor": 2, "notice": 3}
_COUNT_KEYS = ("count", "num", "total", "value", "alarm_count")
_SEVERITY_KEYS = ("severity", "level", "alarm_level", "name")


def _fetch(s: MgmtSession, api: str, active: bool) -> MgmtResult:
    return s.fetch(api, {"is_active": active, "is_convergence": False, "offset": 0, "limit": PAGE_SIZE})


def _row(s: MgmtSession, rec: Mapping[str, Any], active: bool) -> Dict[str, Any]:
    return {"alarm_id": rec.get("alarm_id"), "alarm_name": rec.get("alarm_name"),
            "severity": str(rec.get("severity") or "").lower() or None, "status": rec.get("status"),
            "active": active, "instance_id": rec.get("instance_id"), "node_id": rec.get("node_id"),
            "first_alarm_time": _clock.to_db(rec.get("first_alarm_time"), s.clock),
            "last_alarm_time": _clock.to_db(rec.get("last_alarm_time"), s.clock),
            "description": flatten.text(rec.get("description"))}


def _mine(rec: Mapping[str, Any], info: instance.InstanceInfo) -> bool:
    nodes = set(info.node_ids())
    return str(rec.get("instance_id") or "") == info.instance_id or str(rec.get("node_id") or "") in nodes


def _keep(rows: List[Dict[str, Any]], win: Window) -> List[Dict[str, Any]]:
    return [r for r in rows if r["active"] or win.overlaps(r["first_alarm_time"], r["last_alarm_time"])]


def _ordered(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """激活在前,同组按级别,再按最近触发时间倒序(两次稳定排序)。"""
    by_time = sorted(rows, key=lambda r: r.get("last_alarm_time") or "", reverse=True)
    return sorted(by_time, key=lambda r: (0 if r.get("active") else 1,
                                          SEVERITY_ORDER.get(str(r.get("severity") or ""), 9)))


def alarms(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, *,
           active_only: bool = False, **kw: Any) -> MgmtResult:
    """本实例的平台告警(api.tpops.alarm.records,只有 TPOPS 有):当前激活的全部 + 时间窗内出现过的历史告警。

    缺省时间窗:最近 DEFAULT_HOURS 小时。active_only=True 只取激活的。
    rows 一条告警一行,激活在前、同组按级别(critical > major > minor > notice)和最近触发时间倒序:
    alarm_id、alarm_name、severity(小写)、status(activated / cleared / recovered)、active(布尔)、instance_id、node_id、
    first_alarm_time、last_alarm_time(数据库时钟)、description。
    历史那一次没取到时照样交出激活的,失败另记一笔账(覆盖账本里能看到「调了 2 次,1 次取到」)。"""
    api, info, fail = instance.target(s, apis.T_ALARMS)
    if fail is not None:
        return fail
    win, bad = s.window_or_fail(api, start, end, DEFAULT_HOURS)
    if bad is not None:
        return bad
    current = _fetch(s, api, True)
    if not current.ok:
        return s.settle(current)
    raw = [(r, True) for r in flatten.records(current.raw, "records")]
    notes = [win.note] if win.note else []
    if not active_only:
        history = _fetch(s, api, False)
        if history.ok:
            raw += [(r, False) for r in flatten.records(history.raw, "records")]
        else:
            s.settle(history)
            notes.append("历史告警没取到(%s),下面只有当前激活的" % history.note)
    mine = [_row(s, r, active) for r, active in raw if _mine(r, info)]
    rows = _ordered(_keep(mine, win))
    other = len(raw) - len(mine)
    if other:
        notes.append("平台另有 %d 条告警不属于本实例,已略去" % other)
    return s.finish(current, rows, ";".join(n for n in notes if n))


def _count_rows(raw: Any, key: str, scope: str) -> List[Dict[str, Any]]:
    rows = []
    for item in flatten.records(raw, key):
        severity = flatten.first(item, *_SEVERITY_KEYS)
        count = flatten.num(flatten.first(item, *_COUNT_KEYS))
        rows.append({"scope": scope, "severity": str(severity or "").lower() or None, "count": count})
    return rows


def alarm_counts(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, **kw: Any) -> MgmtResult:
    """平台当前告警数量概览(api.tpops.alarm.counts,只有 TPOPS 有;不分实例,是整个平台的数)。start / end 不用。

    rows 每个范围 × 级别一行:scope(system 系统告警 / instance 实例告警)、severity(小写)、count(条)。"""
    api = apis.T_ALARM_COUNTS
    if not s.pick(api):
        return s.not_enabled(api)
    res = s.fetch(api, {})
    if not res.ok:
        return s.settle(res)
    rows = (_count_rows(res.raw, "system_severity_statistics", "system")
            + _count_rows(res.raw, "instance_severity_statistics", "instance"))
    return s.finish(res, rows, "" if rows else "平台没有返回分级统计")
