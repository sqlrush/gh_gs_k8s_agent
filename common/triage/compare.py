"""深挖档:时段对比(故障窗口 vs 基线窗口) —— 一次并发完成负载/等待/SQL/参数四维差值计算。

典型用法(diagnose.py compare):
  输入故障窗口快照号(--cur-begin / --cur-end)与基线窗口(--base-begin / --base-end),
  并发拉取 env.wdr_load_series(两段) + diag.wdr_wait_series + diag.sql_baseline_compare + change.config_diff,
  纯脚本输出「时间模型差值 + 次数/单次耗时拆解 + 新上榜 SQL + 参数变更」与可并入台账的 EvidenceItem。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import io_util
from ..evidence.ledger import EvidenceItem
from ..grmp.safe_call import SafeResult, format_unavailable, safe_run
from . import compare_more as tmore
from . import wait_event_delta as twed
from . import parse_time as tparse
from . import sql_delta as tsql

DEFAULT_COMPARE_TIMEOUT_S = 10.0


def _flt(row: Mapping[str, Any], *keys: str) -> Optional[float]:
    for k in keys:
        if k in row and row[k] not in (None, ""):
            try:
                return float(row[k])
            except (TypeError, ValueError):
                continue
    return None


@dataclass(frozen=True)
class WaitDelta:
    wait_class: str
    cur_ms: Optional[float]
    base_ms: Optional[float]
    delta_ms: Optional[float]
    ratio: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "wait_class": self.wait_class,
            "cur_ms": round(self.cur_ms, 2) if self.cur_ms is not None else None,
            "base_ms": round(self.base_ms, 2) if self.base_ms is not None else None,
            "delta_ms": round(self.delta_ms, 2) if self.delta_ms is not None else None,
            "ratio": round(self.ratio, 2) if self.ratio is not None else None,
        }


@dataclass(frozen=True)
class CompareReport:
    cur_window: Tuple[int, int]
    base_window: Tuple[int, int]
    cur_db_time_ms: Optional[float]
    base_db_time_ms: Optional[float]
    db_time_delta_ms: Optional[float]
    db_time_ratio: Optional[float]
    wait_deltas: Tuple[WaitDelta, ...] = ()
    sql_deltas: Tuple[tsql.SqlDeltaItem, ...] = ()
    config_diffs: Tuple[Dict[str, Any], ...] = ()
    evidence: Tuple[EvidenceItem, ...] = ()
    skipped_items: Tuple[str, ...] = ()
    new_sqls: Tuple[Dict[str, Any], ...] = ()                 # 基线窗口里没有的语句(compare_more,v1.6.2)
    parse_cur: Optional[Tuple[float, float, float]] = None    # 解析 / 计划耗时(秒, DB_TIME 秒, 占比 %)
    parse_base: Optional[Tuple[float, float, float]] = None
    io_events: Tuple[twed.EventDelta, ...] = ()               # IO 事件两段的次数与单次耗时(wait_event_delta)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cur_window": list(self.cur_window),
            "base_window": list(self.base_window),
            "cur_db_time_ms": self.cur_db_time_ms,
            "base_db_time_ms": self.base_db_time_ms,
            "db_time_delta_ms": self.db_time_delta_ms,
            "db_time_ratio": round(self.db_time_ratio, 2) if self.db_time_ratio is not None else None,
            "wait_deltas": [w.to_dict() for w in self.wait_deltas],
            "sql_deltas": [s.to_dict() for s in self.sql_deltas],
            "config_diffs": list(self.config_diffs),
            "evidence": [e.to_dict() for e in self.evidence],
            "skipped_items": list(self.skipped_items),
            "new_sqls": [dict(s) for s in self.new_sqls],
            "io_event_deltas": [d.to_dict() for d in self.io_events],
            "parse_plan": {"cur": list(self.parse_cur) if self.parse_cur else None,
                           "base": list(self.parse_base) if self.parse_base else None},
        }


def _sum_db_time_ms(
    series_rows: Sequence[Mapping[str, Any]],
    window: Optional[Tuple[int, int]] = None,
) -> Optional[float]:
    """累计量需要起止两个有效快照端点；缺测、端点缺失或计数器重置时不计算差值。"""
    if not series_rows:
        return None
    if any("db_time_ms" in r or "db_time_delta_ms" in r for r in series_rows):
        values = [_flt(r, "db_time_ms", "db_time_delta_ms") for r in series_rows]
        return round(sum(values), 2) if all(v is not None and v >= 0 for v in values) else None
    if window is not None and any("snapshot_id" in r for r in series_rows):
        points: Dict[int, float] = {}
        for r in series_rows:
            val = _flt(r, "db_time")
            try:
                snap = int(r["snapshot_id"])
            except (KeyError, TypeError, ValueError):
                return None
            if val is None or val < 0:
                return None
            points[snap] = val
        ordered = [v for _, v in sorted(points.items())]
        if window[0] not in points or window[1] not in points or any(b < a for a, b in zip(ordered, ordered[1:])):
            return None
        return round((points[window[1]] - points[window[0]]) / 1000, 2)
    values = [_flt(r, "db_time") for r in series_rows]
    if len(values) < 2 or any(v is None or v < 0 for v in values) or any(b < a for a, b in zip(values, values[1:])):
        return None
    return round((values[-1] - values[0]) / 1000, 2)


def _agg_waits(rows: Sequence[Mapping[str, Any]], window: Tuple[int, int]) -> Dict[str, Optional[float]]:
    """窗口返回的类别计时。出现但缺少端点、读数无效或计数器重置的类别保留为未知。"""
    counters: Dict[str, Dict[int, float]] = {}
    totals: Dict[str, Optional[float]] = {}
    invalid = set()
    for r in rows:
        cls = str(r.get("wait_type") or r.get("wait_class") or r.get("type") or r.get("event") or "").strip()
        if not cls:
            continue
        microseconds = "total_wait_us" in r or "wait_us" in r
        val = _flt(r, "total_wait_us", "wait_us") if microseconds else _flt(r, "wait_time_ms", "total_wait_time_ms", "wait_time")
        if val is None or val < 0:
            invalid.add(cls)
            continue
        if microseconds and "snapshot_id" in r:
            try:
                snap = int(r["snapshot_id"])
            except (TypeError, ValueError):
                invalid.add(cls)
                continue
            by_snap = counters.setdefault(cls, {})
            by_snap[snap] = by_snap.get(snap, 0.0) + val
        else:
            # 兼容输入的窗口汇总行；白名单的累计计数均带 snapshot_id。
            totals[cls] = totals.get(cls, 0.0) + (val / 1000 if microseconds else val)
    for cls, points in counters.items():
        values = [v for _, v in sorted(points.items())]
        if window[0] not in points or window[1] not in points or any(b < a for a, b in zip(values, values[1:])):
            invalid.add(cls)
        else:
            totals[cls] = (points[window[1]] - points[window[0]]) / 1000
    totals.update(dict.fromkeys(invalid))
    return totals


def _sql_window_evidence(sqls: Sequence[tsql.SqlDeltaItem]) -> List[EvidenceItem]:
    business = [s for s in sqls if not s.is_maintenance]
    top = next((s for s in business if s.delta_db_ms is not None and s.delta_db_ms > 0), None)
    facts = []
    if top is not None:
        facts.append(EvidenceItem(
            id="", source="compare.sql_delta", kind="measured", category="sql_delta",
            metric="sql_delta", value=round(top.delta_db_ms, 1), contribution_pct=top.delta_share_pct,
            objects=(top.sql_id,), summary="头号增量 SQL %s：增量占比 %.1f%%（驱动=%s）"
            % (top.sql_id, top.delta_share_pct, top.driver), confirmed=True))
    partial = next((s for s in business if s.driver == "baseline_unobserved"), None)
    if partial is not None:
        facts.append(EvidenceItem(
            id="", source="compare.sql_window_current", kind="measured", category="sql",
            metric="sql_window_current", value=partial.cur_db_ms, objects=(partial.sql_id,),
            summary="SQL %s 在故障窗口实测 %d 次、累计 %.1fms，可见基线缺少同对象的完整计数。"
            % (partial.sql_id, partial.cur_calls, partial.cur_db_ms), confirmed=True))
    return facts


def _build_compare_evidence(
    cur_db: Optional[float],
    base_db: Optional[float],
    delta_db: Optional[float],
    ratio_db: Optional[float],
    w_deltas: Sequence[WaitDelta],
    sql_deltas: Sequence[tsql.SqlDeltaItem],
    cfg_diffs: Sequence[Dict[str, Any]],
) -> Tuple[EvidenceItem, ...]:
    evs: List[EvidenceItem] = []
    ratio_txt = ("（%.2fx）" % ratio_db) if ratio_db is not None else ""
    if delta_db is not None and cur_db is not None and base_db is not None:
        evs.append(EvidenceItem(
            id="", source="compare.load", kind="measured", category="time_model",
            metric="db_time_delta_ms", value=round(delta_db, 1), baseline=round(base_db, 1),
            summary="数据库总耗时：故障段 %.1fms vs 基线段 %.1fms，变化 %+.1fms%s"
            % (cur_db, base_db, delta_db, ratio_txt), confirmed=True,
        ))
    if w_deltas and w_deltas[0].delta_ms is not None and w_deltas[0].delta_ms > 0:
        top_w = w_deltas[0]
        evs.append(EvidenceItem(
            id="", source="compare.wait", kind="measured", category="wait",
            metric=top_w.wait_class, value=round(top_w.cur_ms, 1), baseline=round(top_w.base_ms, 1),
            summary="最大增量等待类 %s：%.1fms vs 基线 %.1fms（%+.1fms）"
            % (top_w.wait_class, top_w.cur_ms, top_w.base_ms, top_w.delta_ms), confirmed=True,
        ))
    evs.extend(_sql_window_evidence(sql_deltas))
    if cfg_diffs:
        names = [str(r.get("param_name") or r.get("name") or r.get("param") or "")
                 for r in cfg_diffs[:4] if r.get("param_name") or r.get("name") or r.get("param")]
        evs.append(EvidenceItem(
            id="", source="compare.config_diff", kind="measured", category="change",
            metric="config_diff_count", value=len(cfg_diffs), objects=tuple(names),
            summary="两窗口间参数变化 %d 项：%s" % (len(cfg_diffs), "、".join(names) or "见明细"), confirmed=True,
        ))
    return tuple(evs)


def compute_compare(
    *,
    cur_window: Tuple[int, int],
    base_window: Tuple[int, int],
    cur_load_rows: Sequence[Mapping[str, Any]],
    base_load_rows: Sequence[Mapping[str, Any]],
    cur_wait_rows: Sequence[Mapping[str, Any]],
    base_wait_rows: Sequence[Mapping[str, Any]],
    sql_compare_rows: Sequence[Mapping[str, Any]],
    config_diff_rows: Sequence[Mapping[str, Any]],
    skipped_items: Sequence[str] = (),
    new_end_rows: Sequence[Mapping[str, Any]] = (),
    new_begin_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    new_base_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    cur_time_rows: Sequence[Mapping[str, Any]] = (),
    base_time_rows: Sequence[Mapping[str, Any]] = (),
    cur_event_rows: Sequence[Mapping[str, Any]] = (),
    base_event_rows: Optional[Sequence[Mapping[str, Any]]] = None,
) -> CompareReport:
    """纯函数计算故障窗口与基线窗口的 4 维差值与证据列表。"""
    cur_db = _sum_db_time_ms(cur_load_rows, cur_window)
    base_db = _sum_db_time_ms(base_load_rows, base_window)
    delta_db = cur_db - base_db if cur_db is not None and base_db is not None else None
    ratio_db = (cur_db / base_db) if cur_db is not None and base_db and base_db > 0 else None

    cur_w = _agg_waits(cur_wait_rows, cur_window)
    base_w = _agg_waits(base_wait_rows, base_window)
    w_deltas: List[WaitDelta] = []
    for cls in sorted(cur_w.keys() | base_w.keys()):
        c_ms, b_ms = cur_w.get(cls), base_w.get(cls)
        if c_ms is None and b_ms is None:
            continue
        delta = c_ms - b_ms if c_ms is not None and b_ms is not None else None
        ratio = c_ms / b_ms if c_ms is not None and b_ms else None
        w_deltas.append(WaitDelta(cls, c_ms, b_ms, delta, ratio))
    w_deltas.sort(key=lambda w: (w.delta_ms is not None, w.delta_ms or 0), reverse=True)

    sql_deltas = tsql.analyze_sql_deltas(sql_compare_rows, (), ())
    cfg_diffs = tuple(dict(r) for r in config_diff_rows if isinstance(r, Mapping))
    evs = _build_compare_evidence(cur_db, base_db, delta_db, ratio_db, w_deltas, sql_deltas, cfg_diffs)
    new_sqls = tmore.new_statements(new_end_rows, new_begin_rows, new_base_rows, [s.sql_id for s in sql_deltas], cur_db)
    parse_cur, parse_base = tparse.shares(cur_time_rows), tparse.shares(base_time_rows)
    io_events = twed.event_deltas(cur_event_rows, base_event_rows) if base_event_rows is not None else ()
    return CompareReport(
        cur_window=cur_window, base_window=base_window, cur_db_time_ms=cur_db, base_db_time_ms=base_db,
        db_time_delta_ms=delta_db, db_time_ratio=ratio_db, wait_deltas=tuple(w_deltas[:6]),
        sql_deltas=sql_deltas, config_diffs=cfg_diffs,
        evidence=(*evs, *tmore.evidence(new_sqls, parse_cur, parse_base),
                  *twed.compare_evidence(io_events, cur_window, base_window)), skipped_items=tuple(skipped_items),
        new_sqls=new_sqls, parse_cur=parse_cur, parse_base=parse_base, io_events=io_events,
    )


def collect_compare(
    runner: Any,
    *,
    cur_begin: int,
    cur_end: int,
    base_begin: int,
    base_end: int,
    timeout_s: float = DEFAULT_COMPARE_TIMEOUT_S,
) -> CompareReport:
    """1 次并发执行时段对比所需的全部只读查询(6 条 + compare_more 的 5 条 + wait_event_delta 的 2 条,单项超时降级)。"""
    jobs = {
        "cur_load": lambda: safe_run(runner, "env.wdr_load_series", {"begin_snap": cur_begin, "end_snap": cur_end}),
        "base_load": lambda: safe_run(runner, "env.wdr_load_series", {"begin_snap": base_begin, "end_snap": base_end}),
        "cur_wait": lambda: safe_run(runner, "diag.wdr_wait_series", {"begin_snap": cur_begin, "end_snap": cur_end}),
        "base_wait": lambda: safe_run(runner, "diag.wdr_wait_series", {"begin_snap": base_begin, "end_snap": base_end}),
        "sql_cmp": lambda: safe_run(runner, "diag.sql_baseline_compare", {
            "cur_b": cur_begin, "cur_e": cur_end, "base_b": base_begin, "base_e": base_end, "limit": 15,
        }),
        "cfg_diff": lambda: safe_run(runner, "change.config_diff", {"begin_snap": base_end, "end_snap": cur_end}),
        **tmore.jobs(runner, cur_begin, cur_end, base_begin, base_end),
        **twed.compare_jobs(runner, cur_begin, cur_end, base_begin, base_end),
    }
    out, _timed_out = io_util.run_daemon_tasks(
        jobs,
        max_workers=4,
        timeout_s=timeout_s,
        on_error=lambda k, exc: SafeResult(script=k, ok=False, error=str(exc)[:200]),
        on_timeout=lambda k, budget: SafeResult(script=k, ok=False, skipped_reason="单项超时(%.0fs)" % budget),
    )

    rows = lambda k: out[k].rows if out[k].ok else ()
    skipped = format_unavailable(list(out.values()))
    return compute_compare(
        cur_window=(cur_begin, cur_end),
        base_window=(base_begin, base_end),
        cur_load_rows=rows("cur_load"),
        base_load_rows=rows("base_load"),
        cur_wait_rows=rows("cur_wait"),
        base_wait_rows=rows("base_wait"),
        sql_compare_rows=rows("sql_cmp"),
        config_diff_rows=rows("cfg_diff"),
        skipped_items=skipped,
        new_end_rows=rows("new_end"),
        new_begin_rows=out["new_begin"].rows if out["new_begin"].ok else None,
        new_base_rows=out["new_base"].rows if out["new_base"].ok else None,
        cur_time_rows=rows("cur_time"),
        base_time_rows=rows("base_time"),
        cur_event_rows=rows("cur_events"),
        base_event_rows=out["base_events"].rows if out["base_events"].ok else None,
    )


def _render_sql_windows(sqls: Sequence[tsql.SqlDeltaItem], new_sqls: Sequence[Mapping[str, Any]] = ()) -> List[str]:
    every = [s for s in sqls if not s.is_maintenance]
    business = every[:3]
    # 基线里没有的语句排在有增量的后面,按故障窗口耗时补列最大的两条(v1.6.2):不然窗口里最重的新语句可能不在列
    unobserved = sorted((s for s in every[3:] if s.delta_db_ms is None), key=lambda s: -(s.cur_db_ms or 0))[:2]
    business = [*business, *unobserved]
    lines = ["- **Top SQL 窗口计时**："] if business or new_sqls else []
    for item in business:
        if item.delta_db_ms is None:
            lines.append("  - sql_id=%s：故障窗口实测 %d 次、累计 %.1fms，可见基线缺少同对象的完整计数。"
                         % (item.sql_id, item.cur_calls, item.cur_db_ms))
        else:
            lines.append("  - sql_id=%s：增量占比 %.1f%%，驱动=%s%s" % (item.sql_id, item.delta_share_pct,
                         item.driver, "（计划跳变）" if item.plan_drifted else ""))
    lines.extend("  - " + tmore.new_sql_text(item) for item in new_sqls)
    return lines


def render_compare_markdown(report: CompareReport) -> str:
    """将时段对比渲染为精简 Markdown 概要(≤2 KB)。"""
    ratio_s = ("（%.2fx）" % report.db_time_ratio) if report.db_time_ratio is not None else ""
    lines = [
        "## 时段对比（故障快照 %d~%d vs 基线快照 %d~%d）"
        % (report.cur_window[0], report.cur_window[1], report.base_window[0], report.base_window[1]),
        (("- **数据库总耗时**：%.1fms vs %.1fms（%+.1fms%s）" % (report.cur_db_time_ms, report.base_db_time_ms,
           report.db_time_delta_ms, ratio_s)) if report.db_time_delta_ms is not None else "- 时间模型差值缺少可比的完整快照"),
    ]
    top_w = [w for w in report.wait_deltas if w.delta_ms is not None][:3]
    if top_w:
        lines.append("- **等待类变化**：" + "；".join(
            "%s %+.1fms（%.1fms→%.1fms）" % (w.wait_class, w.delta_ms, w.base_ms, w.cur_ms) for w in top_w
        ))
    else:
        lines.append("- 两个窗口缺少可比较的等待计时")
    for w in report.wait_deltas:
        if w.delta_ms is None:
            cur = "未取得" if w.cur_ms is None else "%.1fms" % w.cur_ms
            base = "未取得" if w.base_ms is None else "%.1fms" % w.base_ms
            lines.append(f"- {w.wait_class} 的故障段计时{cur}，基线段计时{base}。")
    lines.extend(twed.compare_lines(report.io_events))
    lines.extend(_render_sql_windows(report.sql_deltas, report.new_sqls))
    parse = tmore.parse_line(report.parse_cur, report.parse_base)
    if parse:
        lines.append("- " + parse)
    if report.config_diffs:
        names = [str(r.get("param_name") or r.get("name") or r.get("param") or "?") for r in report.config_diffs[:5]]
        lines.append("- **快照间参数变更（%d 项）**：%s" % (len(report.config_diffs), "、".join(names)))
    else:
        lines.append("- **快照间参数变更**：本次未取得变更记录")
    if report.skipped_items:
        lines.append("- **单项降级**：%s" % "；".join(report.skipped_items[:2]))
    return "\n".join(lines).rstrip() + "\n"


NO_HOUR_PAIR = "最近完整小时缺少可比的整点快照，不能用更宽的时段替代。"
NO_PRIOR_PAIR = "昨天同一时段缺少可比的整点快照，不能用别的时段代替。"
# 库钟与快照钟相差不超过这么多分钟时(库钟略早于下一个整点快照),那个整点算「最近完整小时」的终点
CLOCK_SLACK_MIN = 15


@dataclass(frozen=True)
class HourWindow:
    """最近完整小时及昨天同一时段的整点快照对(timing 与 compare --last-hour 同一口径)。"""
    start: Any
    end: Any
    cur: Optional[Tuple[int, int]]
    prior: Optional[Tuple[int, int]]
    db_now: Any = None
    skewed: bool = False      # 库钟早于本时段终点快照:按快照记录的最近完整小时


def _hour_pairs(runner, db_now):
    """库钟、整点快照与「取一对整点」的办法。只用实际存在的整点，跨天也不用编号减 24。"""
    from .. import windata

    clock = windata.clock(runner, with_stats_reset=False)
    now = clock.db_now if clock else db_now
    if now is None:
        raise ValueError("缺少数据库时钟，请先刷新实例信息。")
    points = windata.snapshot_points(runner)

    def pair(left, right):
        ids = [{pt.ref for pt in points if pt.at == when} for when in (left, right)]
        if not all(len(group) == 1 for group in ids):
            return None
        a, b = (next(iter(group)) for group in ids)
        if 0 < a < b and not (clock and clock.reset_at and left < clock.reset_at <= right):
            return a, b
        return None

    return now, pair


def _hour_window(now, pair, start):
    import datetime as dt
    end = start + dt.timedelta(hours=1)
    day = dt.timedelta(days=1)
    cur = pair(start, end)
    prior = pair(start - day, end - day) if cur else None
    return HourWindow(start, end, cur, prior if prior and prior[1] < cur[0] else None, now, skewed=end > now)


def last_hour_window(runner, db_now, *, slack_min=0):
    """库钟上一个完整小时(与 timing 同一口径)及昨天同一时段。slack_min>0 时,库钟离下一个整点不到这么多分钟、
    上一个完整小时又没有整点快照的,改用以那个整点为终点的一小时(库钟比快照钟慢几分钟时,最近完整小时的终点快照
    记在库钟之后)。都没有时 cur 为 None。"""
    import datetime as dt
    now, pair = _hour_pairs(runner, db_now)
    floor = now.replace(minute=0, second=0, microsecond=0)
    window = _hour_window(now, pair, floor - dt.timedelta(hours=1))
    ahead = floor + dt.timedelta(hours=1)
    if window.cur or slack_min <= 0 or ahead - now > dt.timedelta(minutes=slack_min):
        return window
    shifted = _hour_window(now, pair, floor)
    return shifted if shifted.cur else window


def skew_note(window: HourWindow) -> str:
    """库钟早于本时段终点快照时的说明行(timing 与 compare --last-hour 同一句);没有偏差时为空串。"""
    if not window.skewed or window.db_now is None:
        return ""
    gap = max(1, round((window.end - window.db_now).total_seconds() / 60))
    return (f"数据库此刻 {window.db_now:%H:%M}，比本时段终点快照的整点早约 {gap} 分钟"
            "（库钟与快照钟有偏差），按快照记录的最近完整小时对比。")


def last_hour_timing(runner, db_now):
    """先报库钟上一个完整小时。只用实际存在的整点，跨天也不用编号减 24。库钟比快照钟慢、离下一个整点不到
    CLOCK_SLACK_MIN 分钟且那个整点有快照时，与 compare --last-hour 同一口径取以它为终点的一小时并写明偏差(v1.7.8:
    原来按库钟取上一小时缺起点快照就报错，首答没有本时段读数)。"""
    import math

    window = last_hour_window(runner, db_now, slack_min=CLOCK_SLACK_MIN)
    start, end, cur = window.start, window.end, window.cur
    if not cur:
        raise ValueError(NO_HOUR_PAIR)
    args = {"begin_snap": cur[0], "end_snap": cur[1]}
    load = safe_run(runner, "env.wdr_load_series", args)
    waits = safe_run(runner, "diag.wdr_wait_series", args)
    total = _sum_db_time_ms(load.rows, cur)
    locks = [v for k, v in _agg_waits(waits.rows, cur).items() if k.lower() == "lock"]

    def duration(v):
        return (" " + format(v, ",.3f").rstrip("0").rstrip(".") + " ms") if v is not None and math.isfinite(v) else "未核实"

    result = [f"数据库时间 {start:%Y-%m-%d %H:%M} 至 {end:%Y-%m-%d %H:%M}（快照 {cur[0]} 至 {cur[1]}）",
              "数据库总耗时" + duration(total) + "，锁等待" + duration(locks[0] if len(locks) == 1 else None) + "。"]
    if skew_note(window):
        result.append(skew_note(window))
    result.extend(format_unavailable([load, waits]))
    prior = window.prior
    if prior:
        result.append(f"仅追问昨天同期时使用：compare --cur-begin {cur[0]} --cur-end {cur[1]} "
                      f"--base-begin {prior[0]} --base-end {prior[1]}")
    return "\n".join(result)


def last_hour_compare_window(runner, db_now):
    """compare --last-hour:首问 timing 没取到读数时,只凭会话定窗口(v1.7.8)。本时段沿用 timing 的「库钟上一个
    完整小时」,库钟比快照钟慢、离下一个整点不到 CLOCK_SLACK_MIN 分钟时改用以那个整点为终点的一小时;基线是昨天
    同一时段。返回 (HourWindow, 窗口说明行);缺哪一对就报错,不用更宽或别的时段替代。"""
    window = last_hour_window(runner, db_now, slack_min=CLOCK_SLACK_MIN)
    if not window.cur:
        raise ValueError(NO_HOUR_PAIR)
    if not window.prior:
        raise ValueError(NO_PRIOR_PAIR)
    cur, prior = window.cur, window.prior
    import datetime as dt
    day = dt.timedelta(days=1)
    lines = [f"本时段：数据库时间 {window.start:%Y-%m-%d %H:%M} 至 {window.end:%Y-%m-%d %H:%M}（快照 {cur[0]} 至 {cur[1]}）；"
             f"昨天同期：{window.start - day:%Y-%m-%d %H:%M} 至 {window.end - day:%Y-%m-%d %H:%M}（快照 {prior[0]} 至 {prior[1]}）"]
    if skew_note(window):
        lines.append(skew_note(window))
    return window, "\n".join(lines)
