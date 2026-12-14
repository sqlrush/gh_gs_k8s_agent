"""窗口对比里的「新增语句」先和前一天同时段核对(v1.7.0)。

**为什么要有。** 首诊窗口对比的基线是紧挨在前、快照个数相同的一段(winsnap._base_pair),不是同期。
diag.sql_baseline_compare 的 new_sql 是「快照里早有这条语句、基线那段一次没执行」—— 每天定时跑一次的作业
(日报过程、夜间导出……)落在所问窗口里跑 1 次、紧挨在前那段 0 次,正好是这个样子,于是被记成
「新增业务语句贡献窗口内耗时增量」候选,回执的判断模板默认拿它交 confirmed。现场每碰上一次就是一次误报。

**怎么核对(不加白名单脚本,只按语句号取)。** winsnap 另选一对前一天同时段的快照(prior_pair:两端各取离当前两端
减一天最近的快照,差得超过 PRIOR_SLACK 或中间跨过重启 / 统计重置就没有)。业务前 3 条里判成 new_sql 的(最多 3 条),
逐条用 sqltune.stat_trend(按 unique_sql_id 取近 DAYS 天各快照时刻这条语句的累计次数与耗时,sqltune 的趋势用的
同一条)取数,两端快照相减:前一天同时段执行过的,改记 driver=recurring,带上前一天的调用次数与单次耗时,摘要写明
「前一天同时段也执行了 N 次…不算新增」,不出「新增业务语句」候选,也不作调度线索(dispatch.sql_needs_check)。
每条只取这一条语句的几十行(每小时一个快照时两天 48 行),不在生产库上大范围取全部语句。

**哪些照旧。** 前一天同时段没执行过、那对快照里缺任一端(新环境、快照保留期短)、核对失败、首诊时限不够,
都按原来的 new_sql 处理 —— 没有同期快照时不会把语句都当成定时的;核对失败与时限不够记进单项降级。
只改「新增」这一种判定:增量、排序、其余驱动分类都不动。
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import time
from typing import Any, Callable, List, Mapping, Optional, Sequence, Tuple

from ..grmp.safe_call import format_unavailable, safe_run

SCRIPT = "sqltune.stat_trend"
RECURRING = "recurring"
NEW_SQL = "new_sql"
DAY = _dt.timedelta(days=1)
# 前一天那段的端点与「当前端点减一天」最多差这么多(当前段长的 PRIOR_SLACK_SHARE,封顶 PRIOR_SLACK_MAX):
# 整点快照每天的时刻只差几秒;差出半小时以上就不是同一时段了
PRIOR_SLACK_SHARE = 0.25
PRIOR_SLACK_MAX = _dt.timedelta(minutes=30)
DAYS = 2                    # stat_trend 往回看两天:所问窗口不超过一天时,前一天那对快照都在里面
TOP_BUSINESS = 3            # 只核对会成为证据的业务前 3 条(pack._add_sql_and_change_evidence 同数)
MIN_LEFT_S = 1.0            # 首诊剩余时间不到这么多秒就不核对
SKIP_NOTE = "前一天同时段的同期核对没做：首诊时限不够，窗口里判成新增的语句可能是每天定时跑的"


def prior_pair(points: Sequence[Any], start: Any, end: Any, reset_at: Optional[_dt.datetime]
               ) -> Optional[Tuple[Any, Any]]:
    """前一天同时段的一对快照(timewin.Point);找不到、差得太远或跨过重启 / 统计重置时 None。"""
    snaps = [p for p in points if getattr(p, "kind", "") == "snapshot"]
    span = end.at - start.at
    slack = min(PRIOR_SLACK_MAX, span * PRIOR_SLACK_SHARE)
    begin, finish = _nearest(snaps, start.at - DAY, slack), _nearest(snaps, end.at - DAY, slack)
    if begin is None or finish is None or begin.at >= finish.at:
        return None
    if reset_at is not None and begin.at < reset_at <= finish.at:
        return None
    return begin, finish


def _nearest(points: Sequence[Any], target: _dt.datetime, slack: _dt.timedelta) -> Optional[Any]:
    near = [p for p in points if abs(p.at - target) <= slack]
    return min(near, key=lambda p: (abs(p.at - target), p.at)) if near else None


def _new_ids(sqls: Sequence[Any]) -> List[str]:
    """业务前 3 条里判成 new_sql、语句号是整数的(stat_trend 的参数是整数)。"""
    head = [s for s in sqls if not s.is_maintenance][:TOP_BUSINESS]
    return [s.sql_id for s in head if s.driver == NEW_SQL and str(s.sql_id).lstrip("-").isdigit()]


def prior_run(rows: Sequence[Mapping[str, Any]], prior: Tuple[int, int]) -> Optional[Tuple[int, float]]:
    """stat_trend 的行 → 前一天那段的 (调用次数, 合计耗时 ms);缺任一端快照、没执行过或计数倒退时 None。"""
    at = {}
    for row in rows:
        try:
            at = {**at, int(float(row.get("snapshot_id"))): (float(row.get("calls")), float(row.get("total_us")))}
        except (TypeError, ValueError):
            continue
    b, e = (int(x) for x in prior)
    if b not in at or e not in at:
        return None
    calls, total_us = at[e][0] - at[b][0], at[e][1] - at[b][1]
    return (int(calls), total_us / 1000.0) if calls > 0 and total_us >= 0 else None


def mark(sqls: Sequence[Any], runs: Mapping[str, Tuple[int, float]]) -> Tuple[Any, ...]:
    """new_sql 里前一天同时段也执行过的(runs:语句号 → 前一天那段的次数与耗时)改记 recurring;新对象,原对象不动。"""
    return tuple(_marked(s, runs.get(s.sql_id)) for s in sqls)


def _marked(item: Any, run: Optional[Tuple[int, float]]) -> Any:
    if item.driver != NEW_SQL or run is None:
        return item
    calls, db_ms = run
    return dataclasses.replace(item, driver=RECURRING, prior_calls=calls, prior_avg_ms=round(db_ms / calls, 2))


def note(item: Any) -> str:
    """证据摘要末尾的一句;不是 recurring 时为空串。"""
    if getattr(item, "driver", "") != RECURRING:
        return ""
    return ("；前一天同时段也执行了 %d 次（单次 %.1f ms），是按时定时执行的语句，基线那段没轮到它，不算新增"
            % (item.prior_calls, item.prior_avg_ms))


def observe(runner: Any, sqls: Sequence[Any], prior: Optional[Tuple[int, int]], *, deadline: float,
            clock: Callable[[], float] = time.monotonic) -> Tuple[Tuple[Any, ...], List[str]]:
    """(核对后的语句清单, 单项降级说明)。没有判成新增的、或没有那对快照时原样返回,不调中间件。"""
    items, ids = tuple(sqls), _new_ids(sqls)
    if prior is None or not ids:
        return items, []
    runs: dict = {}
    notes: List[str] = []
    for sid in ids:
        if deadline - clock() < MIN_LEFT_S:
            return mark(items, runs), [*notes, SKIP_NOTE]
        res = safe_run(runner, SCRIPT, {"sid": int(sid), "days": DAYS})
        if not res.ok:
            notes = [*notes, *format_unavailable([res])]
            continue
        run = prior_run(res.rows, prior)
        runs = {**runs, sid: run} if run else runs
    return mark(items, runs), notes
