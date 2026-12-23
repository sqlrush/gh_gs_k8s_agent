"""首诊窗口模式的自取数:所问时段过去之后还留着痕迹的几样东西,取到就写进台账。

  · 活跃会话:gs_asp 落表样本按分钟、按应用(diag.asp_app_series),对之前同样长的一段 —— 分钟级,看得出那几分钟谁在忙;
  · WDR:用 timewin.cover 选包住所问时段的最小快照对,比较这一对与之前同样长的一对的回滚、提交增量 ——
    粒度是快照间隔,看不出是哪几分钟,摘要里明说;
  · 内存类问题再读实例的动态内存峰值:那是实例启动以来的最大值,没有时间,摘要里明说。

快照对比所问时段长得多时,不把整段 WDR 时间模型当成所问时段的负载(小时级的累计会把那几分钟摊薄),只取计数增量。
取不到的(脚本失败、没有样本、快照没包住)不入账:覆盖缺口由首诊原有的时段覆盖说明交代。
时间一律按数据库所在时区。
"""
from __future__ import annotations

import datetime as _dt
import re
import statistics
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .. import timewin, windata
from . import hist_xact
from ..grmp.safe_call import safe_run

ASP_SCRIPT = "diag.asp_app_series"
ASP_LIMIT = 2000                   # 每分钟每个应用一行:几十分钟 × 几十个应用,留足余量
LOAD_SCRIPT = "env.wdr_load_series"
MEM_SCRIPT = "memanalyze.instance"
TASK_ACTIVE, TASK_WDR, TASK_MEMORY = "triage.window_active", "triage.window_wdr", "triage.window_memory"
SOURCES = (TASK_ACTIVE, TASK_WDR, TASK_MEMORY)

SURGE_RATIO, SURGE_MIN = 3.0, 20.0          # 峰值分钟 ≥ 对照段中位数 3 倍,且多出 20 个以上活跃会话
ROLLBACK_RATIO, ROLLBACK_MIN = 3.0, 100     # 回滚增量 ≥ 之前同长一段的 3 倍,且不少于 100 次
PEAK_NEAR = 0.95                            # 动态内存峰值到上限的 95% 算顶到上限

METRIC_ACTIVE_SURGE, METRIC_ACTIVE_PEAK = "window_active_surge", "window_active_peak"
METRIC_ROLLBACK_SURGE, METRIC_ROLLBACK = "window_rollback_surge", "window_rollback"
METRIC_PEAK_NEAR, METRIC_PEAK = "dynamic_peak_near_limit", "dynamic_peak_ratio"
# 带对象的实测异常:可以作为潜在根因的落点;支撑项:没有对象,但能和落点一起引用
ANOMALY_METRICS = frozenset({METRIC_ACTIVE_SURGE})
SUPPORT_METRICS = frozenset({METRIC_ROLLBACK_SURGE, METRIC_PEAK_NEAR})

_TS = "%Y-%m-%d %H:%M:%S"
_MEMORY_RE = re.compile(r"内存|memory|\bOOM\b|out of memory", re.I)
_NO_APP = "（无应用名）"


@dataclass(frozen=True)
class Fact:
    """一条窗口实测。fields() 给首诊证据(TriageEvidence)用,编号由首诊统一分配。"""
    source: str
    summary: str
    metric: str
    value: Any = None
    baseline: Any = None
    objects: Tuple[str, ...] = ()
    category: str = "load"
    # 活跃会话这条才有:之前同长一段 + 所问时段每分钟的平均活跃会话合计(分钟升序),给时间模型补拐点;不进台账
    minutes: Tuple[Tuple[str, float], ...] = ()

    def fields(self) -> Dict[str, Any]:
        return {"summary": self.summary, "metric": self.metric, "value": self.value,
                "baseline": self.baseline, "objects": self.objects}


def memory_question(text: str) -> bool:
    return bool(_MEMORY_RE.search(text or ""))


def _span(begin_time: str, end_time: str) -> Optional[Tuple[_dt.datetime, _dt.datetime]]:
    try:
        begin, end = (timewin.parse_time(str(v)[:19], "时间") for v in (begin_time, end_time))
    except ValueError:
        return None
    return (begin, end) if begin < end else None


def _hm(t: _dt.datetime) -> str:
    return t.strftime("%H:%M")


def _label(begin: _dt.datetime, end: _dt.datetime) -> str:
    return "%s–%s" % (begin.strftime("%m-%d %H:%M"), _hm(end))


def tasks(runner, begin_time: str, end_time: str, *, memory: bool, query: str = "") -> Dict[str, Any]:
    """首诊并发任务:每个任务返回 Fact 元组(取不到就是空元组)。时段写法不对时不加任务。"""
    span = _span(begin_time, end_time)
    if span is None:
        return {}
    out = {TASK_ACTIVE: lambda: active(runner, *span), TASK_WDR: lambda: wdr(runner, *span)}
    if hist_xact.requested(query):
        def long_transactions():
            threshold = hist_xact.seconds(query)
            data = hist_xact.collect(runner, *span, threshold, 10)
            summary = hist_xact.review_windows(data, threshold)
            return (Fact(hist_xact.SCRIPT, summary, "sampled_long_transactions", data.count,
                         category="environment" if data.count is None else "load"),)
        out[hist_xact.SCRIPT] = long_transactions
    if memory:
        out[TASK_MEMORY] = lambda: peak_memory(runner)
    return out


def facts_of(raw: Dict[str, Any]) -> Tuple[Fact, ...]:
    """从首诊原始结果里按固定顺序取出窗口实测。"""
    out: List[Fact] = []
    for key in (hist_xact.SCRIPT, *SOURCES):
        value = raw.get(key)
        if isinstance(value, tuple):
            out.extend(f for f in value if isinstance(f, Fact))
    return tuple(out)


# ---------------------------------------------------------------- 活跃会话(gs_asp 落表样本)

def _per_minute(rows) -> Dict[str, Dict[str, float]]:
    out: Dict[str, Dict[str, float]] = {}
    for r in rows:
        minute = str(r.get("minute_ts") or "")[:16]
        if not minute:
            continue
        apps = out.setdefault(minute, {})
        try:
            avg = float(r.get("avg_active") or 0)
        except (TypeError, ValueError):
            continue
        if avg > 0:
            app = str(r.get("app_name") or "") or _NO_APP
            apps[app] = apps.get(app, 0.0) + avg
    return out


def _series(runner, begin: _dt.datetime, end: _dt.datetime) -> Optional[Dict[str, Dict[str, float]]]:
    res = safe_run(runner, ASP_SCRIPT, {"begin_time": begin.strftime(_TS), "end_time": end.strftime(_TS),
                                        "datname": "", "limit": ASP_LIMIT})
    return _per_minute(res.rows) if res.ok else None


def active(runner, begin: _dt.datetime, end: _dt.datetime) -> Tuple[Fact, ...]:
    cur = _series(runner, begin, end)
    if not cur or not any(cur.values()):
        return ()
    base = _series(runner, begin - (end - begin), begin) or {}
    totals = {m: sum(a.values()) for m, a in cur.items()}
    minute = max(totals, key=lambda m: (totals[m], m))
    apps = cur[minute]
    top = max(apps.items(), key=lambda kv: (kv[1], kv[0]))
    base_totals = [sum(a.values()) for a in base.values()]
    median = statistics.median(base_totals) if base_totals else None
    peak = totals[minute]
    surge = median is not None and peak >= median * SURGE_RATIO and peak - median >= SURGE_MIN
    text = ("所问时段 %s 里 %s 这一分钟平均活跃会话 %.1f，主要是 %s %.1f"
            % (_label(begin, end), minute[11:16], peak, top[0], top[1]))
    if median is not None:
        text += "；之前同样长的一段每分钟中位数 %.1f%s" % (
            median, "，是它的 %.1f 倍" % (peak / median) if median > 0 else "")
    text += "（gs_asp 落表样本，分钟级；空闲连接不采样，看不出各会话用了多少内存）"
    # 两段在边界那一分钟会各有一部分样本,以所问时段那份为准
    series = {**{m: sum(a.values()) for m, a in base.items()}, **totals}
    minutes = tuple((m + ":00", round(v, 2)) for m, v in sorted(series.items()))
    return (Fact(TASK_ACTIVE, text, METRIC_ACTIVE_SURGE if surge else METRIC_ACTIVE_PEAK,
                 round(peak, 1), None if median is None else round(median, 1), (top[0],), minutes=minutes),)


# ---------------------------------------------------------------- WDR 快照对

def _pairs(begin, end, runner):
    """包住所问时段的快照对与之前同样长的一对(按快照个数);包不住返回 None。"""
    ck = windata.clock(runner, with_stats_reset=False)
    points = sorted(windata.snapshot_points(runner), key=lambda p: p.at)
    if ck is None or not points:
        return None
    cov = timewin.cover(begin, end, points, ck.db_now, reset_at=ck.reset_at, started_at=ck.postmaster_start,
                        slack=timewin.endpoint_slack(begin, end))     # 与 winsnap 同一端点容忍,两处选出同一对
    if not (cov.complete and cov.start and cov.end and cov.start.kind == cov.end.kind == "snapshot"):
        return None
    i, j = points.index(cov.start), points.index(cov.end)
    prev = points[i - (j - i)] if i - (j - i) >= 0 else None
    if prev is not None and ck.reset_at is not None and prev.at < ck.reset_at:
        prev = None
    return prev, cov.start, cov.end


def _counter(rows: Sequence[dict], sid, key) -> Optional[int]:
    for r in rows:
        if str(r.get("snapshot_id")) == str(sid):
            try:
                return int(float(r.get(key)))
            except (TypeError, ValueError):
                return None
    return None


def _delta(rows, a, b, key) -> Optional[int]:
    x, y = _counter(rows, a, key), _counter(rows, b, key)
    return y - x if x is not None and y is not None and y >= x else None


def wdr(runner, begin: _dt.datetime, end: _dt.datetime) -> Tuple[Fact, ...]:
    pairs = _pairs(begin, end, runner)
    if pairs is None:
        return ()
    prev, start, stop = pairs
    res = safe_run(runner, LOAD_SCRIPT, {"begin_snap": int((prev or start).ref), "end_snap": int(stop.ref)})
    rollback = _delta(res.rows, start.ref, stop.ref, "xact_rollback") if res.ok else None
    if rollback is None:
        return ()
    commit = _delta(res.rows, start.ref, stop.ref, "xact_commit")
    base = _delta(res.rows, prev.ref, start.ref, "xact_rollback") if prev is not None else None
    minutes = (stop.at - start.at).total_seconds() / 60.0
    text = "包住所问时段的 WDR %s → %s 这一段回滚 %d 次" % (start.label(), stop.label(), rollback)
    if commit is not None:
        text += "、提交 %d 次" % commit
    if base is not None:
        text += "；之前同样长的 %s → %s 回滚 %d 次" % (prev.label(), start.label(), base)
        if base > 0:
            text += "（%.1f 倍）" % (rollback / base)
    text += "。这一对快照相隔约 %.0f 分钟，看不出增量出在哪几分钟" % minutes
    surge = base is not None and rollback >= ROLLBACK_MIN and rollback >= max(base, 1) * ROLLBACK_RATIO
    return (Fact(TASK_WDR, text, METRIC_ROLLBACK_SURGE if surge else METRIC_ROLLBACK, rollback, base),)


# ---------------------------------------------------------------- 动态内存峰值(内存类问题)

def peak_memory(runner) -> Tuple[Fact, ...]:
    res = safe_run(runner, MEM_SCRIPT, {})
    if not res.ok:
        return ()
    mem = {}
    for r in res.rows:
        try:
            mem[str(r.get("memorytype") or "")] = float(r.get("memorymbytes"))
        except (TypeError, ValueError):
            continue
    peak, limit = mem.get("dynamic_peak_memory"), mem.get("max_dynamic_memory")
    if peak is None or not limit:
        return ()
    ratio = peak / limit
    text = ("动态内存峰值 dynamic_peak_memory %.0f MB，是上限 max_dynamic_memory %.0f MB 的 %.1f%%；"
            "这是实例启动以来的最大值，没有时间，单凭它不能确定就出在所问时段" % (peak, limit, ratio * 100))
    # 实测值是峰值占上限的百分比;上限已写在摘要里,不当「基线」填,免得被读成「与基线持平」
    return (Fact(TASK_MEMORY, text, METRIC_PEAK_NEAR if ratio >= PEAK_NEAR else METRIC_PEAK,
                 round(ratio * 100, 1), None, category="memory"),)
