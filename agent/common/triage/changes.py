"""变更追溯共享采集与渲染模块 —— 供首诊包(概要模式)与 gaussdb-changes 技能共用。

一次并发拉取 4 项只读信号(单项 10s 超时降级,永不拖垮主流程):
  1. env.fingerprint      重启时间与统计重置时间
  2. change.recent_ddl    近 N 小时业务对象 DDL 新建/修改
  3. change.recent_stats  近 N 小时 ANALYZE / VACUUM 统计信息更新
  4. change.config_diff   两个 WDR 快照间的 GUC 参数差异(若提供快照区间)
  5. config.db_role_settings 库级 / 用户级参数覆盖(1.6.1,只在 gaussdb-changes 里取,见 collect_changes)

第 5 项为什么放进变更追溯:「计划突然变了」最常见的人为原因之一是有人对某个库 ALTER DATABASE … SET enable_* /
对某个账号 ALTER ROLE … SET work_mem,而 WDR 快照的参数差异只记实例级参数、DDL 目录也不记这类操作 —— 前四项都看不到。
系统表里没有设置时间,所以只能列出「现在有哪些覆盖」,报告里写明不能据此判断是不是这段时间设的。
"""
from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import change_hints, io_util, role_settings, stats_trace, timeline as tl
from ..grmp.values import as_bool, is_null
from ..grmp.safe_call import SafeResult, collect_stale_findings, format_unavailable, safe_run

SUMMARY_MAX_BYTES = 1536
DEFAULT_TIMEOUT_S = 10.0


@dataclass(frozen=True)
class ChangesReport:
    """变更追溯结构化结果。"""
    hours: int
    start_time: str = ""
    stats_reset: str = ""
    restarted_within_window: bool = False
    ddl_items: Tuple[Dict[str, str], ...] = ()
    stats_items: Tuple[Dict[str, str], ...] = ()
    config_diffs: Tuple[Dict[str, str], ...] = ()
    timeline: Tuple[tl.TimelineEvent, ...] = ()
    skipped_items: Tuple[str, ...] = ()
    stale_findings: Tuple[Dict[str, Any], ...] = ()

    measured_sources: Tuple[str, ...] = ()
    # 库级 / 用户级参数覆盖(当前状态,不是变更记录;不计入 has_changes)
    role_overrides: Tuple[role_settings.Override, ...] = ()

    @property
    def overrides_measured(self) -> bool:
        return role_settings.SCRIPT in self.measured_sources

    def count(self, name: str):
        script, records = {
            "DDL": ("change.recent_ddl", self.ddl_items),
            "统计/回收更新": ("change.recent_stats", self.stats_items),
            "GUC 参数变化": ("change.config_diff", self.config_diffs),
        }[name]
        return len(records) if records or script in self.measured_sources else None

    def count_summary(self) -> str:
        parts = []
        for name, unit in (("DDL", "项"), ("统计/回收更新", "表"), ("GUC 参数变化", "项")):
            n = self.count(name)
            parts.append(f"{name} {n} {unit}" if n is not None else f"{name}未取数")
        return " ｜ ".join(parts)

    @property
    def has_changes(self) -> bool:
        return bool(self.restarted_within_window or self.ddl_items or self.stats_items or self.config_diffs)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "hours": self.hours,
            "start_time": self.start_time,
            "stats_reset": self.stats_reset,
            "restarted_within_window": self.restarted_within_window,
            "ddl_count": self.count("DDL"),
            "stats_count": self.count("统计/回收更新"),
            "config_diff_count": self.count("GUC 参数变化"),
            "ddl_items": list(self.ddl_items),
            "stats_items": list(self.stats_items),
            "config_diffs": list(self.config_diffs),
            "timeline": [e.to_dict() for e in self.timeline],
            "skipped_items": list(self.skipped_items),
            "stale_findings": list(self.stale_findings),
            **({"db_role_overrides": role_settings.to_dicts(self.role_overrides)} if self.overrides_measured else {}),
        }


def _run_parallel(
    tasks: Mapping[str, Callable[[], SafeResult]],
    *,
    max_workers: int = 4,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> Dict[str, SafeResult]:
    out, _timed_out = io_util.run_daemon_tasks(
        tasks,
        max_workers=max(1, min(max_workers, max(1, len(tasks)))),
        timeout_s=timeout_s,
        on_error=lambda name, exc: SafeResult(script=name, ok=False, error=str(exc)[:200]),
        on_timeout=lambda name, budget: SafeResult(script=name, ok=False, skipped_reason="超时(>%.0fs)" % budget),
    )
    return out


def _recent_restart(start_time: str, hours: int) -> bool:
    st_dt = tl.parse_ts(start_time)
    if st_dt is None:
        return False
    now = tl.parse_ts(tl.format_ts(st_dt.now(tl.TZ_SHANGHAI)))
    if now is None:
        return False
    return 0.0 <= (now - st_dt).total_seconds() <= max(1, hours) * 3600.0


DDL_OBJECTS_MAX = 10    # 首诊变更证据里最多点名几个 DDL 对象(写作素材做变更归因核对用)


def ddl_objects(report: Optional["ChangesReport"], limit: int = DDL_OBJECTS_MAX) -> Tuple[str, ...]:
    """窗口内 DDL 目录里的对象(模式.对象名),按出现先后去重;首诊变更证据把它们记作对象。"""
    if report is None:
        return ()
    names = (".".join(p for p in (row.get("schema_name"), row.get("object_name")) if p) for row in report.ddl_items)
    return tuple(dict.fromkeys(n for n in names if n))[:limit]


def _ddl_kind(row: Mapping[str, Any]) -> str:
    kind = row.get("object_type") or "-"
    if kind != "i":
        return kind
    flag = row.get("is_primary")
    if not is_null(flag):
        try:
            return "i，主键索引" if as_bool(flag) else "i，非主键索引"
        except ValueError:
            pass
    return "i，索引，主键属性未知"


# 统计重置时刻记成首诊台账里可引用的一条(v1.7.2 rc9):原先只进时间线,引用不了,证据门的现成组合(分项读数配统计重置时刻
# 作时间吻合)因此出不来。写法与 gaussdb-changes 记的那条(skillrecord/changes.py)相同,指标名与 evidence/readings.RESET_METRIC
# 一致;来源另起名字,不与「triage.changes」那条(写作素材按它列变更核查范围)混在一起。时刻取库给出的钟点到秒,认不出不猜。
RESET_SOURCE = "triage.stats_reset"
RESET_CATEGORY = "变更概况"
RESET_METRIC = "统计重置时刻"
RESET_OBJECT = "实例"
_WALL_CLOCK = re.compile(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(:\d{2})?")


def reset_fields(report: Optional[ChangesReport]) -> Optional[Dict[str, Any]]:
    """首诊台账里统计重置时刻那一条的字段(TriageEvidence 除编号外的各项);没取到、格式认不出时为 None。"""
    found = _WALL_CLOCK.search(str(getattr(report, "stats_reset", "") or ""))
    if not found:
        return None
    ts = "%s %s%s" % (found.group(1), found.group(2), found.group(3) or ":00")
    return {"source": RESET_SOURCE, "category": RESET_CATEGORY, "metric": RESET_METRIC, "value": ts,
            "objects": (RESET_OBJECT,), "ts": ts,
            "summary": "统计重置那一刻，%s：%s 的 %s = %s" % (RESET_CATEGORY, RESET_OBJECT, RESET_METRIC, ts)}


def _build_change_timeline(
    start_time: str,
    stats_reset: str,
    ddls: Sequence[Mapping[str, str]],
    stats: Sequence[Mapping[str, str]],
    diffs: Sequence[Mapping[str, str]],
) -> Tuple[tl.TimelineEvent, ...]:
    events: List[Optional[tl.TimelineEvent]] = []
    if start_time:
        events.append(tl.make_event(start_time, source="env.fingerprint", category="restart",
                                    summary="实例启动/重启时间点"))
    if stats_reset:
        events.append(tl.make_event(stats_reset, source="env.fingerprint", category="stats_reset",
                                    summary="统计信息重置时间点"))
    for row in ddls:
        ts = row.get("mtime") or row.get("ctime") or ""
        obj = ".".join(p for p in (row.get("schema_name"), row.get("object_name")) if p)
        events.append(tl.make_event(
            ts, source="change.recent_ddl", category="ddl",
            summary="DDL 对象目录(%s): %s" % (_ddl_kind(row), obj or "未知对象"),
            objects=(obj,) if obj else (),
        ))
    for row in stats:
        ts = max((row.get(k) or "" for k in ("last_analyze", "last_autoanalyze", "last_vacuum", "last_autovacuum")),
                 default="")
        obj = ".".join(p for p in (row.get("schema_name"), row.get("table_name")) if p)
        events.append(tl.make_event(
            ts, source="change.recent_stats", category="stats",
            summary="统计/回收更新: %s" % (obj or "未知表"),
            objects=(obj,) if obj else (),
        ))
    return tl.build_timeline(events)


def build_changes_report(
    res: Mapping[str, SafeResult],
    *,
    hours: int = 24,
    db_timezone: str = "",
) -> ChangesReport:
    """由已拉取的变更查询结果拼装 ChangesReport(供首诊包扁平化并发复用,避免嵌套线程池)。"""
    fp_res = res.get("env.fingerprint")
    fp_row = fp_res.rows[0] if (fp_res and fp_res.rows) else {}
    start_time = str(fp_row.get("start_time") or "").strip()
    stats_reset = str(fp_row.get("stats_reset") or "").strip()
    ddls = res["change.recent_ddl"].rows if res.get("change.recent_ddl") and res["change.recent_ddl"].ok else ()
    stats = res["change.recent_stats"].rows if res.get("change.recent_stats") and res["change.recent_stats"].ok else ()
    diffs = res["change.config_diff"].rows if res.get("change.config_diff") and res["change.config_diff"].ok else ()
    ovr = res.get(role_settings.SCRIPT)
    overrides = role_settings.parse(ovr.rows) if ovr is not None and ovr.ok else ()

    all_results = [v for v in res.values() if isinstance(v, SafeResult)]
    skipped = tuple(format_unavailable(all_results))
    stales = tuple(f.to_dict() for f in collect_stale_findings(all_results))
    timeline = _build_change_timeline(start_time, stats_reset, ddls, stats, diffs)

    st_dt = tl.parse_ts(start_time, default_tz=tl.resolve_tz(db_timezone)) if start_time else None
    restarted = False
    if st_dt is not None:
        from . import reltime   # 「此刻」取库的钟点(库钟与本机钟一致时与本机钟相同),与库里的启动时刻同一参照系
        now = tl.parse_ts(reltime.local_now(db_timezone), default_tz=tl.resolve_tz(db_timezone))
        restarted = bool(now is not None and 0.0 <= (now - st_dt).total_seconds() <= max(1, int(hours)) * 3600.0)

    return ChangesReport(
        hours=int(hours),
        measured_sources=tuple(k for k, v in res.items() if v.ok),
        start_time=start_time,
        stats_reset=stats_reset,
        restarted_within_window=restarted,
        ddl_items=ddls,
        stats_items=stats,
        config_diffs=diffs,
        timeline=timeline,
        skipped_items=skipped,
        stale_findings=stales,
        role_overrides=overrides,
    )


def auto_diff_range(points: Sequence[Any], hours: int) -> Optional[Tuple[int, int]]:
    """没给快照区间时 GUC 差异比哪两次快照(v1.7.3 rc5):最近一次快照,与回溯 hours 小时之前最近的一次
    (快照保留不到那么久时取最早的一次)。points 是 windata.snapshot_points 的端点(ref 是快照号);
    不足两次或不成区间返回 None。参数「前一晚被改了」这类变化,只看此刻的参数值是看不出来的。"""
    pts = sorted((p for p in points if getattr(p, "ref", None) is not None), key=lambda p: p.at)
    if len(pts) < 2:
        return None
    end = pts[-1]
    cutoff = end.at - _dt.timedelta(hours=max(1, int(hours)))
    older = [p for p in pts[:-1] if p.at <= cutoff]
    begin = older[-1] if older else pts[0]
    return (int(begin.ref), int(end.ref)) if int(begin.ref) < int(end.ref) else None


def collect_changes(
    runner: Any,
    *,
    hours: int = 24,
    limit: int = 50,
    begin_snap: Optional[int] = None,
    end_snap: Optional[int] = None,
    max_workers: int = 4,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> ChangesReport:
    """并发采集实例近期变更(DDL、统计信息、GUC 差异与重启时间),单项失败自动降级。"""
    tasks: Dict[str, Callable[[], SafeResult]] = {
        "env.fingerprint": lambda: safe_run(runner, "env.fingerprint"),
        "change.recent_ddl": lambda: safe_run(runner, "change.recent_ddl", {"hours": int(hours), "limit": int(limit)}),
        "change.recent_stats": lambda: safe_run(runner, "change.recent_stats", {"hours": int(hours), "limit": int(limit)}),
        # 当前生效的库级 / 用户级参数覆盖(postgres 库执行,一次读共享系统表);首诊包不取(pack.py 自己的任务表)
        role_settings.SCRIPT: lambda: safe_run(runner, role_settings.SCRIPT),
    }
    if begin_snap is not None and end_snap is not None and int(begin_snap) < int(end_snap):
        tasks["change.config_diff"] = lambda: safe_run(
            runner, "change.config_diff", {"begin_snap": int(begin_snap), "end_snap": int(end_snap)},
        )

    res = _run_parallel(tasks, max_workers=max_workers, timeout_s=timeout_s)
    return build_changes_report(res, hours=int(hours))


def _trim_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix = "\n…(已截断，完整清单见 --detail 或 --json)\n"
    keep = max(0, max_bytes - len(suffix.encode("utf-8")))
    cut = raw[:keep].decode("utf-8", errors="ignore").rstrip()
    return cut + suffix


def _catalog_chronology(events: Sequence[tl.TimelineEvent]) -> str:
    """在统一时区的秒级时间线上分别比较目录、统计记录与两个时间基准。"""
    seconds = {event.ts for event in events if event.category in ("ddl", "stats")}
    if not seconds:
        return ""
    first, last = min(seconds), max(seconds)
    anchor_names = {"restart": "实例启动", "stats_reset": "统计重置"}
    anchors: Dict[str, List[str]] = {}
    for event in events:
        if event.category in anchor_names:
            anchors.setdefault(event.ts, []).append(anchor_names[event.category])
    facts = []
    for ts, names in anchors.items():
        anchor = "和".join(names)
        relations = [phrase for observed, phrase in (
            (first < ts, f"早于{anchor}"), (ts in seconds, f"与{anchor}同秒"), (last > ts, f"晚于{anchor}"),
        ) if observed]
        if len(relations) == 1:
            facts.append("有时间戳的记录均" + relations[0] + "。")
        else:
            facts.append("，".join("有记录" + relation for relation in relations) + "。")
    return "".join(facts)


OVERRIDE_SUMMARY_CAP = 3   # 概要里最多列几条覆盖(计划类、内存类排在前面);放在 DDL 清单之前,不被 1.5 KB 截断截掉


def _override_lines(report: ChangesReport, detail: bool) -> List[str]:
    """库级 / 用户级参数覆盖。没取(首诊包)不出;取了没有也写一句(「没有」本身就是排除项)。"""
    if not report.overrides_measured:
        return []
    if not report.role_overrides:
        return ["- 库级 / 用户级参数覆盖：没有（各库、各用户新建的连接都用实例级值；会话里 SET 的值查不了）"]
    cap = len(report.role_overrides) if detail else OVERRIDE_SUMMARY_CAP
    return role_settings.brief_lines(report.role_overrides, cap)


def render_changes_markdown(report: ChangesReport, *, detail: bool = False, environment: str = "") -> str:
    """渲染变更追溯输出:概要模式硬控 ≤1.5 KB,明细模式展开全量对象与参数差异。"""
    lines: List[str] = [
        *(["- 实例环境：" + environment] if environment else []),
        "## 近期变更追溯（近 %d 小时）" % report.hours,
        "- 重启/重置：启动 `%s`%s ｜ 统计重置 `%s`" % (
            report.start_time or "未知",
            "（窗口内重启）" if report.restarted_within_window else "",
            report.stats_reset or "未知",
        ),
        "- 采集结果：" + report.count_summary(),
        change_hints.SCOPE_NOTE,
    ]
    if report.ddl_items or report.stats_items:
        chronology = _catalog_chronology(report.timeline)
        if chronology:
            lines.append("- 时间先后：" + chronology)
        sources = []
        if report.ddl_items:
            sources.append("数据库 DDL 审计")
        if report.stats_items:
            sources.append("统计维护作业日志")
        lines.append("- 核实操作及事由时，按对象名和记录时间查阅相应的" + "、".join(sources) + "或已执行的变更单。")
    lines.extend(_override_lines(report, detail))
    ddl_cap = len(report.ddl_items) if detail else 5
    if report.ddl_items:
        lines.append("### DDL 对象目录")
        for r in report.ddl_items[:ddl_cap]:
            obj = ".".join(p for p in (r.get("schema_name"), r.get("object_name")) if p)
            ts = r.get("mtime") or r.get("ctime") or ""
            lines.append("- `%s` (%s) @ %s，对象创建者 %s" % (obj, _ddl_kind(r), ts, r.get("creator") or "-"))
    stat_cap = len(report.stats_items) if detail else 5
    if report.stats_items:
        lines.append("### 统计信息与回收更新")
        lines.extend(stats_trace.stats_line(r, detail=detail) for r in report.stats_items[:stat_cap])
    diff_cap = len(report.config_diffs) if detail else 5
    if report.config_diffs:
        lines.append("### GUC 参数变化")
        for r in report.config_diffs[:diff_cap]:
            lines.append("- `%s`: `%s` → `%s` (%s)" % (
                r.get("param_name", ""), r.get("old_val", ""), r.get("new_val", ""), r.get("context", ""),
            ))
    if report.skipped_items:
        lines.append("- 降级项：" + "；".join(report.skipped_items[:3]))
    text = "\n".join(lines) + "\n"
    return text if detail else _trim_utf8(text, SUMMARY_MAX_BYTES)
