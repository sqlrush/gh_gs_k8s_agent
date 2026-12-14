"""备份与恢复能力(巡检镜像设计 §3.2 ⑤⑦、§4.4 第 20–21 行):备份成没成、IO 高峰是不是恰好在跑备份、能恢复到哪一刻。

可恢复时间段按 **UTC 日期** 查(平台接口只收 'yyyy-mm-dd'),这里把巡检的时间窗换成它覆盖到的 UTC 日期逐日查,
合并成库钟时间段;最多查 MAX_RESTORE_DAYS 天,多出来的在 note 里说明。
"""
from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import apis, clock as _clock, flatten, instance
from .result import MgmtResult
from .session import MgmtSession

DEFAULT_HOURS = 24 * 3           # 「连续两晚备份失败」这类问题要看到前两晚
RESTORE_HOURS = 24
MAX_RESTORE_DAYS = 7
PAGE_SIZE = 100
JOIN_GAP_S = 1                   # 首尾相差不超过这么多秒的两段算连续(平台按 UTC 日截断,相邻两天的段在零点首尾相接)


def _join(*notes: str) -> str:
    return ";".join(n for n in notes if n)


def _backup_row(s: MgmtSession, b: Mapping[str, Any]) -> Dict[str, Any]:
    begin, end = _clock.to_db(b.get("begin_time"), s.clock), _clock.to_db(b.get("end_time"), s.clock)
    a, z = _clock.parse_db(begin), _clock.parse_db(end)
    return {"backup_id": b.get("id"), "type": b.get("type"), "status": b.get("status"), "begin_time": begin,
            "end_time": end, "duration_s": (z - a).total_seconds() if a is not None and z is not None else None,
            "size_mb": flatten.num(b.get("size")), "backup_method": b.get("backup_method"),
            "detail_message": flatten.text(b.get("detail_message"))}


def backups(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, *,
            backup_type: Optional[str] = None, **kw: Any) -> MgmtResult:
    """时间窗内本实例的备份记录:先 api.gaussdb.backup.list,没开通用 api.tpops.backup.list。缺省最近 DEFAULT_HOURS
    小时,超过登记上限(168 小时)截断;backup_type 原样传给平台过滤。

    rows 按开始时间倒序:backup_id、type(备份类型)、status、begin_time、end_time(数据库时钟)、duration_s(秒;
    没结束为 None)、size_mb(MB)、backup_method、detail_message(失败时是平台给的失败原因)。"""
    api, info, fail = instance.target(s, *apis.PREFER["backups"])
    if fail is not None:
        return fail
    win, bad = s.window_or_fail(api, start, end, DEFAULT_HOURS)
    if bad is not None:
        return bad
    res = s.fetch(api, {"instance_id": info.instance_id, "backup_type": backup_type, "offset": 0, "limit": PAGE_SIZE,
                        "begin_time": _clock.db_to_iso_utc(win.start, s.clock),
                        "end_time": _clock.db_to_iso_utc(win.end, s.clock)})
    if not res.ok:
        return s.settle(res)
    items = flatten.records(res.raw, "backups")
    mine = [b for b in items if str(b.get("instance_id") or info.instance_id) == info.instance_id]
    rows = sorted((_backup_row(s, b) for b in mine), key=lambda r: r["begin_time"] or "", reverse=True)
    return s.finish(res, rows, _join(win.note, flatten.window_note(len(items), len(rows), "属于本实例的")))


def _flag(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    return {"true": True, "false": False}.get(str(value).strip().lower()) if value is not None else None


def backup_policy(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, **kw: Any) -> MgmtResult:
    """本实例的自动备份策略:先 api.gaussdb.backup.policy,没开通用 api.tpops.backup.policy。start / end 不用。

    rows 一行:instance_id、backup_window(全量备份时间段,平台字段 start_time 原样,如 '01:30-02:30';不叫 start_time
    是因为它是钟点段而不是时刻)、period(全量备份周期,平台原样)、
    keep_days(保留天数)、differential_period(差量备份周期,分钟;TPOPS 文档字段名拼作 differential_priod)、
    rate_limit(备份限速,MB/s,0 为不限)、status、enable_standby_backup(布尔)、backup_parallel_degree(并行备份任务数);
    数值能转的转成数,平台没给的为 None。备份窗口是平台按东八区显示的钟点段(文档未写时区),与数据库时钟对照时注意。"""
    api, info, fail = instance.target(s, *apis.PREFER["backup_policy"])
    if fail is not None:
        return fail
    res = s.fetch(api, {"instance_id": info.instance_id})
    if not res.ok:
        return s.settle(res)
    pol = flatten.get(res.raw, "backup_policy")
    pol = pol if isinstance(pol, Mapping) else {}
    nums = {k: flatten.num(pol.get(k)) for k in ("keep_days", "rate_limit", "backup_parallel_degree")}
    row = {"instance_id": info.instance_id, "backup_window": pol.get("start_time"), "period": pol.get("period"),
           "keep_days": nums["keep_days"],
           "differential_period": flatten.num(flatten.first(pol, "differential_period", "differential_priod")),
           "rate_limit": nums["rate_limit"], "status": pol.get("status"),
           "enable_standby_backup": _flag(pol.get("enable_standby_backup")),
           "backup_parallel_degree": nums["backup_parallel_degree"]}
    return s.finish(res, [row], "备份窗口是平台显示钟点(东八区),与数据库时钟对照时注意时区与钟差")


def _span_row(a: Optional[str], z: Optional[str], day: str) -> Dict[str, Any]:
    pa, pz = _clock.parse_db(a), _clock.parse_db(z)
    hours = round((pz - pa).total_seconds() / 3600.0, 2) if pa is not None and pz is not None else None
    return {"start_time": a, "end_time": z, "span_hours": hours, "query_date": day}


def _spans(s: MgmtSession, raw: Any, day: str) -> List[Dict[str, Any]]:
    return [_span_row(_clock.to_db(item.get("start_time"), s.clock), _clock.to_db(item.get("end_time"), s.clock), day)
            for item in flatten.records(raw, "restore_time")]


def _bounds(r: Mapping[str, Any]) -> Optional[Tuple[_dt.datetime, _dt.datetime]]:
    a, z = _clock.parse_db(r["start_time"]), _clock.parse_db(r["end_time"])
    return (a, z) if a is not None and z is not None else None


def _merge_spans(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """各日查到的段合成连续的段:重叠或首尾相差不超过 JOIN_GAP_S 秒的并成一段(平台按 UTC 日截断,相邻两天的段在
    UTC 零点、即库钟 08:00 首尾相接,不并会在这里断成两行)。query_date 取并进来的段里最近的那天;时刻认不出的段
    不参与合并,只去重(同一段留最近日期的那条)。按起点倒序交出。"""
    merged: List[Dict[str, Any]] = []
    for r in sorted((r for r in rows if _bounds(r)), key=lambda r: _bounds(r)[0]):
        last = merged[-1] if merged else None
        if last is not None and (_bounds(r)[0] - _bounds(last)[1]).total_seconds() <= JOIN_GAP_S:
            end = max(last["end_time"], r["end_time"], key=_clock.parse_db)
            merged[-1] = _span_row(last["start_time"], end, max(last["query_date"], r["query_date"]))
        else:
            merged.append(dict(r))
    loose = {(r["start_time"], r["end_time"]): dict(r) for r in reversed(rows) if not _bounds(r)}
    return sorted(merged + list(loose.values()), key=lambda r: r["start_time"] or "", reverse=True)


def _fetch_days(s: MgmtSession, api: str, instance_id: str, days: Sequence[str]):
    """逐日取:返回 (各日的段, 第一次取成的结果, 最后一次失败, 没取到的日期)。某天没取到照样取其余天。"""
    rows: List[Dict[str, Any]] = []
    first_ok, last_fail, missed = None, None, []
    for day in days:
        res = s.fetch(api, {"instance_id": instance_id, "date": day})
        if not res.ok:
            last_fail = s.settle(res)
            missed.append("%s(%s)" % (day, res.note))
            continue
        first_ok = first_ok or res
        rows.extend(_spans(s, res.raw, day))
    return rows, first_ok, last_fail, missed


def _earlier_days(oldest: str, count: int) -> Tuple[str, ...]:
    day = _dt.datetime.strptime(oldest, "%Y-%m-%d").date()
    return tuple((day - _dt.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(1, count + 1))


def _look_back(s: MgmtSession, api: str, instance_id: str, oldest: str, budget: int):
    """缺省时间窗里一段可恢复时间段都没有(归档或备份断了一天多,最近可恢复到的那一刻早于窗口):往前逐日补查,
    查到有段的那天就停,最多补 budget 天。返回 (段, 没取到的日期, 说明)。"""
    missed: List[str] = []
    tried = _earlier_days(oldest, budget)
    for day in tried:
        found, _ok, _fail, lost = _fetch_days(s, api, instance_id, (day,))
        missed.extend(lost)
        if found:
            return found, missed, "缺省时间窗里没有可恢复时间段,往前补查到 UTC 日期 %s" % day
    return [], missed, ("往前补查到 UTC 日期 %s 也没有可恢复时间段" % tried[-1]) if tried else ""


def restorable_window(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None,
                      **kw: Any) -> MgmtResult:
    """时间窗覆盖到的各 UTC 日期里可恢复到的时间段:先 api.gaussdb.backup.restore_windows,没开通用
    api.tpops.backup.restore_windows。缺省最近 RESTORE_HOURS 小时(通常是今天和昨天两个 UTC 日期)。
    没给起点、缺省窗口里一段都没有时(归档或备份断了一天多),往前逐日补查,查到有段的那天就停,
    连同缺省窗口最多查 MAX_RESTORE_DAYS 天 —— 「最近只能恢复到哪一刻」不因缺口超过一天、或 UTC 日期怎么切而时有时无。

    rows 按起点倒序,各日的段合成连续段(重叠、首尾相差不超过 JOIN_GAP_S 秒的并成一段):start_time、end_time
    (数据库时钟;平台给的是毫秒时间戳,GaussDB 管理面文档注「UTC+8」,时间戳本身与时区无关,按绝对时刻换算,
    现场核对)、span_hours(小时)、query_date(并进来的段里最近查的那个 UTC 日期)。
    note 里写最近可恢复到的时刻;某天没取到时照样交出其余天,失败另记一笔账。"""
    api, info, fail = instance.target(s, *apis.PREFER["restore"])
    if fail is not None:
        return fail
    win, bad = s.window_or_fail(api, start, end, RESTORE_HOURS)
    if bad is not None:
        return bad
    days = _clock.utc_dates(win.start, win.end, s.clock, MAX_RESTORE_DAYS)
    rows, first_ok, last_fail, missed = _fetch_days(s, api, info.instance_id, days)
    if first_ok is None:
        return last_fail                  # 每天都没取到:失败已逐笔记账,交出最后那次
    back_note = ""
    if start is None and not rows and days:
        rows, lost, back_note = _look_back(s, api, info.instance_id, days[-1], MAX_RESTORE_DAYS - len(days))
        missed = missed + lost
    ordered = _merge_spans(rows)
    latest = max((r["end_time"] for r in ordered if r["end_time"]), default=None)
    notes = _join(win.note, back_note, "最近可恢复到 %s" % latest if latest else "这几天没有可恢复时间段",
                  "没取到的日期:%s" % "、".join(missed) if missed else "")
    return s.finish(first_ok, ordered, notes)
