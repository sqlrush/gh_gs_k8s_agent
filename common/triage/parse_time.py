"""问 CPU 时,最近两个快照区间的解析 / 重写 / 计划耗时占比(1.6.2)。

**为什么要有。** 常量拼进语句时每次执行都要重新解析、生成计划,CPU 被硬解析吃掉;这在语句排行里看不出来
(每条语句都只跑几次),在会话采样里也只是「很多会话各跑各的」。时间模型(snapshot.snap_global_instance_time)
里的 PARSE_TIME / REWRITE_TIME / PLAN_TIME 是直接读数:平时占数据库总耗时不到百分之一,暴涨时一眼可见。
首诊原先只在给了快照对时才取时间模型,问「CPU 一直很高」(此刻)时不看。

**怎么取(不加白名单脚本)。** 问 CPU 且问的是此刻时,取最近三个 WDR 快照(wdr.snapshots),对最近一个区间和
前一个区间各取一次 waitevent.instance_time(与 gaussdb-waitevent 同一条脚本),算解析 + 重写 + 计划耗时
占 DB_TIME 的比例。最近一个区间的占比过门槛、且是前一个区间的几倍时,记一条时间模型证据(不挂对象),
挂在拼常量那一拨的候选上作量级佐证。
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from ..grmp.safe_call import safe_run

SOURCE = "triage.parse_time"
METRIC = "parse_plan_share_pct"
SNAPSHOTS_SCRIPT = "wdr.snapshots"
INSTANCE_SCRIPT = "waitevent.instance_time"
PARSE_STATS = ("PARSE_TIME", "REWRITE_TIME", "PLAN_TIME")
SHARE_PCT = 5.0              # 最近一个区间里解析 + 重写 + 计划占数据库总耗时到这么多
RISE_RATIO = 3.0             # 且是前一个区间的这么多倍(前一个区间取不到时,占比要到 2 × SHARE_PCT)


def _num(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def shares(rows: Sequence[Mapping[str, Any]]) -> Optional[Tuple[float, float, float]]:
    """(解析 + 重写 + 计划秒数, DB_TIME 秒数, 占比 %);取不到 DB_TIME 时 None。"""
    stats: Dict[str, float] = {}
    for row in rows or ():
        name = str(row.get("stat_name") or row.get("snap_stat_name") or "").strip().upper()
        value = _num(row.get("delta_us", row.get("value")))
        if name and value is not None and value >= 0:
            stats[name] = value / 1e6
    db = stats.get("DB_TIME")
    if not db:
        return None
    parse = sum(stats.get(name, 0.0) for name in PARSE_STATS)
    return parse, db, round(parse * 100.0 / db, 1)


def _window(snaps: Sequence[Mapping[str, Any]], newer: int) -> str:
    def clock(row: Mapping[str, Any]) -> str:
        return str(row.get("start_ts") or row.get("end_ts") or "")[5:16]
    return "快照 %s → %s（%s – %s）" % (snaps[newer + 1].get("snapshot_id"), snaps[newer].get("snapshot_id"),
                                     clock(snaps[newer + 1]), clock(snaps[newer]))


def observe(runner: Any) -> Tuple[Dict[str, Any], ...]:
    """在首轮并发里执行(三次调用依次进行)。返回证据字段;取不到或没过门槛时为空。"""
    snaps = safe_run(runner, SNAPSHOTS_SCRIPT, {"limit": 3})
    rows = sorted((r for r in (snaps.rows if snaps.ok else ()) if _num(r.get("snapshot_id")) is not None),
                  key=lambda r: -_num(r.get("snapshot_id")))
    if len(rows) < 2:
        return ()
    ids = [int(_num(r.get("snapshot_id"))) for r in rows]
    latest = safe_run(runner, INSTANCE_SCRIPT, {"b": ids[1], "e": ids[0]})
    cur = shares(latest.rows) if latest.ok else None
    if cur is None:
        return ()
    prev = None
    if len(ids) >= 3:
        before = safe_run(runner, INSTANCE_SCRIPT, {"b": ids[2], "e": ids[1]})
        prev = shares(before.rows) if before.ok else None
    return evidence(rows, cur, prev)


def evidence(snaps: Sequence[Mapping[str, Any]], cur: Tuple[float, float, float],
             prev: Optional[Tuple[float, float, float]]) -> Tuple[Dict[str, Any], ...]:
    parse, db, share = cur
    if share < SHARE_PCT:
        return ()
    if prev is not None:
        if share < RISE_RATIO * max(prev[2], 0.1):
            return ()
        before = "；前一个区间 %s 占 %.1f%%（%.0f 秒），是它的 %.1f 倍" % (
            _window(snaps, 1), prev[2], prev[0], share / max(prev[2], 0.1))
    elif share < 2 * SHARE_PCT:
        return ()
    else:
        before = "；前一个区间取不到，没法对比"
    summary = ("最近一个快照区间 %s 解析、重写、计划耗时合计 %.0f 秒，占数据库总耗时 %.0f 秒的 %.1f%%%s："
               "语句每次执行都在重新解析、生成计划，解析耗时推高 CPU") % (_window(snaps, 0), parse, db, share, before)
    return ({"source": SOURCE, "category": "time_model", "metric": METRIC, "value": share,
             "contribution_pct": min(share, 100.0), "summary": summary},)
