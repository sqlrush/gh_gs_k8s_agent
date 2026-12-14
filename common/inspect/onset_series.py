"""拐点定位的库内序列(v1.7.0 巡检):把白名单 SQL 的结果换成「时刻 → 数值」的序列,交给共用的拐点判定。

库内有四路,分辨率从细到粗:
  · 活跃会话(diag.asp_wait_series):每分钟平均活跃会话数,全部等待事件合计 —— 主序列,分钟级;
  · 慢语句(diag.stmt_hist_series):每分钟被标成慢语句的条数、每分钟语句总耗时;
  · WDR 负载(env.wdr_load_series)与 WDR 等待(diag.wdr_wait_series):快照间隔级,累计量取相邻快照的增量;
    快照间隔通常半小时以上,只在分钟级序列没有发作时兜底。
另有一路只做「拐点前后谁先冒出来」的归属,不参与定拐点:按语句的活跃会话(diag.asp_sql_series)。

**为什么累计量一律取增量。** WDR 的计数是实例启动以来的累计值,直接比大小只会看到单调上升;
相邻快照相减才是每个间隔里的量,计数倒退(重启、统计重置)时整条序列作废(time_model.counter_deltas)。
"""
from __future__ import annotations

import dataclasses
from collections import defaultdict
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..grmp.safe_call import SafeResult, safe_run
from ..triage import time_model, winsnap

ASP_WAIT = "diag.asp_wait_series"
ASP_SQL = "diag.asp_sql_series"
STMT_HIST = "diag.stmt_hist_series"
WDR_LOAD = "env.wdr_load_series"
WDR_WAIT = "diag.wdr_wait_series"

ROW_LIMIT = 2000          # 与 gaussdb-health diag_queries.SERIES_ROW_LIMIT 同值:两小时 × 十几种等待约一两千行
TOP_SQL = 10              # 按语句的序列只看采样最多的前几条
LEADER_MINUTES = 5        # 归属「拐点后谁涨得最多」时,拐点起往后看几分钟
CPU_EVENT = "none"        # gs_asp 没有等待事件 = 在 CPU 上跑

# 各序列判为「明显发作」的最低峰值:平均活跃会话不到 2 个、慢语句每分钟不到 3 条时,倍数再大也是小波动
FLOOR_ACTIVE = 2.0
FLOOR_SLOW = 3.0
FLOOR_DB_MS = 1000.0
FLOOR_WDR_US = 1_000_000.0


@dataclasses.dataclass(frozen=True)
class Series:
    key: str
    label: str
    script: str
    unit: str
    points: Tuple[Tuple[str, float], ...]
    floor: float = 0.0
    node: str = ""

    @property
    def source(self) -> str:
        return ("api:" if self.script.startswith("api.") else "sql:") + self.script


@dataclasses.dataclass(frozen=True)
class DbSeries:
    """库内各路序列 + 归属用的分组 + 取数说明(哪路没取到、为什么)。"""
    series: Tuple[Series, ...]
    waits: Mapping[str, Mapping[str, float]]        # 等待事件 → {分钟: 平均活跃会话}
    sqls: Mapping[str, Mapping[str, float]]         # 语句号 → {分钟: 平均活跃会话}
    sql_text: Mapping[str, str]
    notes: Tuple[str, ...]


def collect(runner: Any, start: str, end: str) -> DbSeries:
    """取库内各路序列。每一路单项降级:没取到写进 notes,不抛。"""
    window = {"begin_time": start, "end_time": end, "limit": ROW_LIMIT}
    asp = safe_run(runner, ASP_WAIT, window)
    stmt = safe_run(runner, STMT_HIST, window)
    sql = safe_run(runner, ASP_SQL, dict(window, top=TOP_SQL))
    waits = _grouped(asp.rows, "wait_event") if asp.ok else {}
    sqls = _grouped(sql.rows, "sql_id", skip=("", "0")) if sql.ok else {}
    series = _asp_series(asp) + _stmt_series(stmt)
    wdr, wdr_notes = _wdr_series(runner, start, end)
    notes = tuple(n for n in (_note(asp), _note(stmt), _note(sql)) if n) + wdr_notes
    return DbSeries(series + wdr, waits, sqls, _sql_text(sql.rows if sql.ok else ()), notes)


def _note(res: SafeResult) -> str:
    if not res.ok:
        return "%s 没取到(%s)" % (res.script, res.reason or "原因未知")
    if len(res.rows) >= ROW_LIMIT:
        return "%s 行数到了上限 %d,时段末尾可能被截断" % (res.script, ROW_LIMIT)
    return ""


def _num(value: Any) -> Optional[float]:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _grouped(rows: Sequence[Mapping[str, Any]], key: str, skip: Tuple[str, ...] = ("",)) -> Dict[str, Dict[str, float]]:
    out: Dict[str, Dict[str, float]] = defaultdict(dict)
    for r in rows:
        name, minute, val = str(r.get(key) or "").strip(), str(r.get("minute_ts") or ""), _num(r.get("avg_active"))
        if name not in skip and minute and val is not None:
            out[name][minute] = out[name].get(minute, 0.0) + val
    return {k: dict(v) for k, v in out.items()}


def _sql_text(rows: Sequence[Mapping[str, Any]]) -> Dict[str, str]:
    return {str(r.get("sql_id")): str(r.get("query_sample") or "") for r in rows
            if str(r.get("sql_id") or "0") != "0" and r.get("query_sample")}


def _asp_series(res: SafeResult) -> Tuple[Series, ...]:
    if not res.ok or not res.rows:
        return ()
    total: Dict[str, float] = {}
    for r in res.rows:
        minute, val = str(r.get("minute_ts") or ""), _num(r.get("avg_active"))
        if minute and val is not None:
            total[minute] = total.get(minute, 0.0) + val
    pts = tuple(sorted(total.items()))
    return (Series("active_sessions", "平均活跃会话", ASP_WAIT, "个", pts, FLOOR_ACTIVE),)


def _stmt_series(res: SafeResult) -> Tuple[Series, ...]:
    if not res.ok or not res.rows:
        return ()
    rows = sorted(res.rows, key=lambda r: str(r.get("minute_ts") or ""))

    def pts(col: str) -> Tuple[Tuple[str, float], ...]:
        return tuple((str(r.get("minute_ts")), _num(r.get(col)) or 0.0) for r in rows if r.get("minute_ts"))
    return (Series("slow_sql", "每分钟慢语句条数", STMT_HIST, "条", pts("slow_cnt"), FLOOR_SLOW),
            Series("stmt_db_ms", "每分钟记下语句的总耗时", STMT_HIST, "毫秒", pts("total_ms"), FLOOR_DB_MS))


def _wdr_series(runner: Any, start: str, end: str) -> Tuple[Tuple[Series, ...], Tuple[str, ...]]:
    """WDR 快照序列(兜底)。时段内没有快照对时不取,说明原因。"""
    plan = winsnap.resolve(runner, start, end)
    if plan is None or not plan.has_pair:
        return (), ("WDR 快照:%s" % (plan.note if plan is not None else "时段写法看不懂,没取快照序列"),)
    snaps = {"begin_snap": plan.begin_snap, "end_snap": plan.end_snap}
    load, wait = safe_run(runner, WDR_LOAD, snaps), safe_run(runner, WDR_WAIT, snaps)
    notes = [n for n in (_note(load), _note(wait)) if n]
    out: List[Series] = []
    if load.ok:
        pts, reset = time_model.counter_deltas(_by_snap(load.rows), "db_time")
        if pts:
            out.append(Series("wdr_db_time", "WDR 快照间隔的 DB 时间", WDR_LOAD, "微秒", tuple(pts), FLOOR_WDR_US))
        if reset:
            notes.append("WDR 负载序列里计数倒退(重启或统计重置),不拿重置后的值相减")
    out.extend(_wdr_wait_series(wait))
    return tuple(out), tuple(notes)


def _by_snap(rows: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    return sorted(rows, key=lambda r: _num(r.get("snapshot_id")) or 0)


def _wdr_wait_series(res: SafeResult) -> List[Series]:
    if not res.ok:
        return []
    by_type: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for r in res.rows:
        by_type[str(r.get("wait_type") or "")].append(r)
    out = []
    for wtype, rows in sorted(by_type.items()):
        pts, _reset = time_model.counter_deltas(_by_snap(rows), "total_wait_us")
        if wtype and pts:
            out.append(Series("wdr_wait_" + wtype.lower(), "WDR 快照间隔的 %s 等待时间" % wtype, WDR_WAIT, "微秒",
                              tuple(pts), FLOOR_WDR_US))
    return out


def leader(groups: Mapping[str, Mapping[str, float]], at: str, minutes_all: Sequence[str],
           minutes: int = LEADER_MINUTES) -> Optional[Tuple[str, float, float]]:
    """拐点前后涨得最多的那一个(等待事件 / 语句):(名字, 拐点前平均, 拐点后平均)。没有上涨的返回 None。
    minutes_all 是有采样的全部分钟:某个等待在某分钟没出现按 0 算,不能只拿它出现过的分钟求平均。"""
    before = [m for m in minutes_all if m < at]
    after = [m for m in sorted(minutes_all) if m >= at][:max(1, minutes)]
    if not before or not after:
        return None
    best = None
    for name, pts in groups.items():
        pre = sum(pts.get(m, 0.0) for m in before) / len(before)
        post = sum(pts.get(m, 0.0) for m in after) / len(after)
        if post > pre and (best is None or post - pre > best[2] - best[1]):
            best = (name, round(pre, 2), round(post, 2))
    return best
