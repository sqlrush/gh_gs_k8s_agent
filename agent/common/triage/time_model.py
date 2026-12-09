"""时间模型解析、openGauss 5.0/7.0 兼容归并、发作形状识别与基线对比 —— 纯函数模块。

严格遵循实测约束:
  · openGauss 7.0 instance_time 含 26 行(含 SRT1_Q..SRT14_HARD_PARSE 细分项),绝不将 SRT* 重复累加进 DB_TIME;
  · 任一增量出现负值即标记计数倒退，实例重启由独立的启动时刻核实;
  · 等待事件排除 STATUS/NONE 空闲等待,与 waitevent.events / wdr.waits 保持同一口径。
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

_IGNORED_WAIT_CLASSES = frozenset({"STATUS", "NONE", ""})
_TOP_INSTANCE_STATS = frozenset({
    "DB_TIME", "CPU_TIME", "EXECUTION_TIME", "DATA_IO_TIME", "NET_SEND_TIME",
    "PLAN_TIME", "PARSE_TIME", "REWRITE_TIME", "PL_EXECUTION_TIME", "PL_COMPILATION_TIME",
})
_LOW_LOAD_DB_MS_PER_S = 20.0
_SIGNIFICANT_INCREASE_RATIO = 1.20


@dataclass(frozen=True)
class TimeModelSummary:
    """窗口或实时时间模型解析结果。"""
    db_time_ms: Optional[float] = None
    cpu_time_ms: Optional[float] = None
    io_time_ms: Optional[float] = None
    net_time_ms: Optional[float] = None
    lock_wait_ms: Optional[float] = None
    lwlock_wait_ms: Optional[float] = None
    wait_io_ms: Optional[float] = None
    dominant_wait_class: str = "OTHER"
    dominant_pct: Optional[float] = None
    top_events: Tuple[Dict[str, Any], ...] = ()
    onset_shape: str = "unknown"       # sudden | gradual | periodic | steady | unknown
    onset_ts: str = ""
    peak_to_baseline_ratio: float = 0.0
    baseline_db_ms_per_s: Optional[float] = None
    current_db_ms_per_s: Optional[float] = None
    db_normal_signal: bool = False
    crosses_restart: bool = False
    ignored_srt_rows: int = 0
    source_kind: str = "measured"      # measured(WDR快照实测) | derived(实时会话快照推导)
    realtime_active_sessions: Optional[int] = None
    realtime_waiting_sessions: Optional[int] = None
    realtime_max_wait_s: Optional[float] = None
    realtime_lock_root: str = ""
    counters_decreased: bool = False
    # 拐点出处:空 = WDR 负载序列判出;否则是补出拐点的那条证据的来源(如 winprobe 的分钟级活跃会话 triage.window_active)
    onset_source: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "db_time_ms": self.db_time_ms,
            "cpu_time_ms": self.cpu_time_ms,
            "io_time_ms": self.io_time_ms,
            "net_time_ms": self.net_time_ms,
            "lock_wait_ms": self.lock_wait_ms,
            "lwlock_wait_ms": self.lwlock_wait_ms,
            "wait_io_ms": self.wait_io_ms,
            "dominant_wait_class": self.dominant_wait_class,
            "dominant_pct": self.dominant_pct,
            "top_events": list(self.top_events),
            "onset_shape": self.onset_shape,
            "onset_ts": self.onset_ts,
            "onset_source": self.onset_source,
            "peak_to_baseline_ratio": self.peak_to_baseline_ratio,
            "baseline_db_ms_per_s": self.baseline_db_ms_per_s,
            "current_db_ms_per_s": self.current_db_ms_per_s,
            "db_normal_signal": self.db_normal_signal,
            "crosses_restart": self.crosses_restart,
            "counters_decreased": self.counters_decreased,
            "ignored_srt_rows": self.ignored_srt_rows,
            "source_kind": self.source_kind,
            "realtime_active_sessions": self.realtime_active_sessions,
            "realtime_waiting_sessions": self.realtime_waiting_sessions,
            "realtime_lock_root": self.realtime_lock_root,
            "realtime_max_wait_s": self.realtime_max_wait_s,
        }


def _num(val: Any) -> float:
    try:
        return float(str(val).strip())
    except (TypeError, ValueError):
        return 0.0


def _series_deltas(rows: Sequence[Mapping[str, Any]], value_key: str) -> Tuple[List[Tuple[str, float]], bool]:
    """将累计计数转为相邻快照增量，并标记是否有计数倒退。"""
    pts: List[Tuple[str, float]] = []
    decreased = False
    prev_val: Optional[float] = None
    for row in rows:
        ts = str(row.get("end_ts") or row.get("start_ts") or "").strip()
        try:
            cur = float(row[value_key])
        except (KeyError, TypeError, ValueError):
            return [], decreased
        if prev_val is not None:
            delta = cur - prev_val
            if delta < 0:
                decreased = True
            else:
                pts.append((ts, delta))
        prev_val = cur
    return ([] if decreased else pts), decreased


def detect_onset_shape(points: Sequence[Tuple[str, float]]) -> Tuple[str, str, float]:
    """识别时间序列发作形状:(shape, onset_ts, peak_to_baseline_ratio)。"""
    clean = [(str(ts or ""), max(0.0, float(v))) for ts, v in points]
    if len(clean) < 3:
        return "unknown", "", 0.0
    vals = [v for _, v in clean]
    peak = max(vals)
    peak_idx = vals.index(peak)
    med = statistics.median(vals)
    # 用前段基线与全窗中位数的较小正值作基线,避免持续阶跃 [100,500,500,500,500] 抬高中位数误判 steady
    lead = vals[:max(1, len(vals) // 3)]
    lead_med = statistics.median(lead)
    pos_cands = [x for x in (med, lead_med) if x > 0]
    base = min(pos_cands) if pos_cands else (min(v for v in vals if v > 0) if any(v > 0 for v in vals) else 1.0)
    ratio = round(peak / base, 2) if base > 0 else 0.0
    if peak <= max(base * _SIGNIFICANT_INCREASE_RATIO, 1.0):
        return "steady", "", ratio

    # 检测周期性多峰(>=2 个高于阈值且中间存在明显回落谷值)
    high_thr = max(base * 1.8, peak * 0.65)
    low_thr = max(base * 1.3, peak * 0.45)
    peaks: List[int] = []
    in_peak = False
    for idx, v in enumerate(vals):
        if v >= high_thr and not in_peak:
            peaks.append(idx)
            in_peak = True
        elif v <= low_thr and in_peak:
            in_peak = False
    if len(peaks) >= 2:
        return "periodic", clean[peaks[0]][0], ratio

    # 识别突变(单步跃升 >= 2x 且起点原本低位)vs 渐变(连续多步爬升)
    if peak_idx > 0:
        prev = vals[peak_idx - 1]
        if prev <= peak * 0.45 and peak >= max(prev * 2.0, base * 1.8):
            return "sudden", clean[peak_idx][0], ratio

    rise_len = 0
    rise_start = peak_idx
    idx = peak_idx
    while idx > 0 and vals[idx] > vals[idx - 1] * 1.05:
        rise_len += 1
        rise_start = idx - 1
        idx -= 1
    if rise_len >= 2:
        return "gradual", clean[rise_start][0], ratio
    return "sudden", clean[peak_idx][0], ratio


def _parse_instance_time(rows: Sequence[Mapping[str, Any]]) -> Tuple[Dict[str, float], bool, int]:
    stats_ms: Dict[str, float] = {}
    decreased = False
    srt_ignored = 0
    for row in rows:
        name = str(row.get("stat_name") or row.get("snap_stat_name") or "").strip().upper()
        if not name:
            continue
        if name.startswith("SRT"):
            srt_ignored += 1
            continue
        if name not in _TOP_INSTANCE_STATS:
            continue
        try:
            raw_us = float(row.get("delta_us", row.get("value")))
        except (TypeError, ValueError):
            continue
        if raw_us < 0:
            decreased = True
            continue
        stats_ms[name] = round(raw_us / 1000.0, 2)
    return stats_ms, decreased, srt_ignored


def _parse_wait_events(rows: Sequence[Mapping[str, Any]]) -> Tuple[Dict[str, float], Tuple[Dict[str, Any], ...], bool]:
    by_class: Dict[str, float] = {}
    events: List[Dict[str, Any]] = []
    decreased = False
    for row in rows:
        wc = str(row.get("wait_class") or row.get("wait_type") or "").strip().upper()
        if wc in _IGNORED_WAIT_CLASSES:
            continue
        try:
            raw_us = float(row.get("wait_us", row.get("total_wait_us")))
        except (TypeError, ValueError):
            continue
        if raw_us < 0:
            decreased = True
            continue
        ms = round(raw_us / 1000.0, 2)
        by_class[wc] = round(by_class.get(wc, 0.0) + ms, 2)
        ev = str(row.get("event") or wc).strip()
        raw_count = row.get("waits") if "waits" in row else row.get("wait_cnt")
        events.append({
            "wait_class": wc,
            "event": ev,
            "wait_ms": ms,
            "waits": int(_num(raw_count)) if raw_count not in (None, "") else None,
        })
    events.sort(key=lambda e: (-e["wait_ms"], e["event"]))
    return by_class, tuple(events[:5]), decreased


def _dominant_wait(stats_ms, waits_ms, counters_decreased):
    buckets = {
        "LOCK_EVENT": waits_ms.get("LOCK_EVENT"),
        "LWLOCK_EVENT": waits_ms.get("LWLOCK_EVENT"),
        "IO_EVENT": stats_ms.get("DATA_IO_TIME"),
        "CPU": stats_ms.get("CPU_TIME"),
        "NETWORK": stats_ms.get("NET_SEND_TIME"),
    }
    if "IO_EVENT" in waits_ms:
        buckets["IO_EVENT"] = max(buckets["IO_EVENT"] or 0.0, waits_ms["IO_EVENT"])
    observed = {key: value for key, value in buckets.items() if value is not None and value > 0}
    if not observed:
        return "OTHER", None
    dominant = max(observed, key=observed.get)
    duration = observed[dominant]
    db_ms = stats_ms.get("DB_TIME")
    # 时间项可能重叠。用实测分母计算占比，分子须在分母内。
    share = round(100 * duration / db_ms, 1) if db_ms and duration <= db_ms and not counters_decreased else None
    return dominant, share


def analyze_time_model(
    instance_time_rows: Sequence[Mapping[str, Any]] = (),
    wait_event_rows: Sequence[Mapping[str, Any]] = (),
    wdr_load_rows: Sequence[Mapping[str, Any]] = (),
    *,
    window_seconds: float = 0.0,
    baseline_db_ms_per_s: Optional[float] = None,
) -> TimeModelSummary:
    """综合 instance_time、wait_events 与 WDR 序列输出时间模型摘要与发作形状。"""
    stats_ms, instance_decreased, srt_ignored = _parse_instance_time(instance_time_rows)
    waits_ms, top_events, waits_decreased = _parse_wait_events(wait_event_rows)
    points, wdr_decreased = _series_deltas(wdr_load_rows, "db_time") if wdr_load_rows else ([], False)
    onset_shape, onset_ts, peak_ratio = detect_onset_shape(points)
    counters_decreased = instance_decreased or waits_decreased or wdr_decreased
    dom_class, dom_pct = _dominant_wait(stats_ms, waits_ms, counters_decreased)

    db_ms = stats_ms.get("DB_TIME")
    lock_ms = waits_ms.get("LOCK_EVENT")
    cur_rate = round(db_ms / window_seconds, 2) if db_ms is not None and window_seconds > 0 else None
    db_normal = cur_rate is not None and not counters_decreased and (
        cur_rate < _LOW_LOAD_DB_MS_PER_S or
        (baseline_db_ms_per_s is not None and baseline_db_ms_per_s > 0
         and cur_rate < baseline_db_ms_per_s * _SIGNIFICANT_INCREASE_RATIO)
    ) and (lock_ms is None or lock_ms < 1000.0)

    return TimeModelSummary(
        db_time_ms=db_ms,
        cpu_time_ms=stats_ms.get("CPU_TIME"),
        io_time_ms=stats_ms.get("DATA_IO_TIME"),
        net_time_ms=stats_ms.get("NET_SEND_TIME"),
        lock_wait_ms=lock_ms,
        lwlock_wait_ms=waits_ms.get("LWLOCK_EVENT"),
        wait_io_ms=waits_ms.get("IO_EVENT"),
        dominant_wait_class=dom_class,
        dominant_pct=dom_pct,
        top_events=top_events,
        onset_shape=onset_shape,
        onset_ts=onset_ts,
        peak_to_baseline_ratio=peak_ratio,
        baseline_db_ms_per_s=baseline_db_ms_per_s,
        current_db_ms_per_s=cur_rate,
        db_normal_signal=db_normal,
        counters_decreased=counters_decreased,
        ignored_srt_rows=srt_ignored,
    )


def snapshot_lock_counts(rows, limit, *, root=None):
    """计算完整采样中前台活跃数与等锁数。指定根会话时只统计通往该根的等待链。"""
    if len(rows) >= limit or any(str(r.get("client_connection")) not in ("0", "1") for r in rows):
        return None, None
    clients = [r for r in rows if str(r["client_connection"]) == "1"]
    if any(not r.get("sessionid") or not r.get("state") for r in clients):
        return None, None
    edges = {str(r["sessionid"]): str(r["block_sessionid"]) for r in rows if r.get("sessionid")
             and str(r.get("block_sessionid") or "0") not in ("0", str(r["sessionid"]))}
    active = {str(r["sessionid"]) for r in clients if r["state"] == "active"}
    def waits_for(sid):
        if sid not in edges:
            return False
        if root is None:
            return True
        seen = set()
        while sid in edges and sid not in seen:
            seen.add(sid)
            sid = edges[sid]
        return sid == str(root)
    return len(active), sum(waits_for(sid) for sid in active)


def derive_realtime_time_model(
    tm: TimeModelSummary,
    *,
    lock_edge_count: int = 0,
    root_count: int = 0,
    total_waiters: Optional[int] = None,
    has_cycle: bool = False,
    root_xact_age_s: float = 0.0,
    active_sessions: Optional[int] = None,
    waiter_sum_wait_s: float = 0.0,
    waiter_max_wait_s: float = 0.0,
) -> TimeModelSummary:
    """实时比例只使用同次会话快照计数。事务年龄与语句运行年龄不能换算成锁等待耗时。"""
    if tm.db_time_ms is not None or tm.dominant_pct is not None:
        return tm
    if lock_edge_count <= 0 or (root_count <= 0 and not has_cycle):
        return replace(tm, realtime_active_sessions=active_sessions, realtime_waiting_sessions=total_waiters)
    valid = active_sessions is not None and total_waiters is not None and 0 < total_waiters <= active_sessions
    return replace(tm, source_kind="derived", dominant_wait_class="LOCK_EVENT",
                   dominant_pct=round(100.0 * total_waiters / active_sessions, 1) if valid else None,
                   realtime_active_sessions=active_sessions, realtime_waiting_sessions=total_waiters,
                   db_normal_signal=False)


def add_evidence(add, tm):
    if tm.source_kind == "derived" and tm.dominant_pct is not None:
        add("triage.time_model", "time_model",
            "同次会话采样中 %d/%d 个活跃会话在等锁（占 %.1f%%）"
            % (tm.realtime_waiting_sessions, tm.realtime_active_sessions, tm.dominant_pct),
            metric="realtime_lock_wait_ratio_pct", value=tm.dominant_pct,
            objects=tuple(x for x in ("锁等待", tm.realtime_lock_root) if x))
    elif tm.realtime_active_sessions is not None and tm.realtime_waiting_sessions is not None:
        add("triage.time_model", "time_model", "本次前台采样：活跃会话 %d 个，等锁会话 %d 个" %
            (tm.realtime_active_sessions, tm.realtime_waiting_sessions), metric="active_sessions", value=tm.realtime_active_sessions)
    elif tm.db_time_ms is not None:
        if tm.dominant_pct is None:
            add("triage.time_model", "time_model", "快照区间数据库总耗时 %.1f ms" % tm.db_time_ms,
                metric="db_time_ms", value=tm.db_time_ms)
        else:
            add("triage.time_model", "time_model",
                "主瓶颈类 %s 占 %.1f%%（数据库总耗时 %.1f ms）"
                % (tm.dominant_wait_class, tm.dominant_pct, tm.db_time_ms),
                metric="dominant_wait_pct", value=tm.dominant_pct, contribution_pct=tm.dominant_pct)


def add_lock_timeout(add, profile, *, include_statement_timeout: bool = False):
    """保留以实际建档时间采得的锁超时参数(及可选的非零单句超时参数)。空值不写入台账。"""
    from ..env_profile.expectations import connection_setting, parse_timeout_sec, timeout_setting
    params = getattr(profile, "param_layer", None)
    if params is None:
        return
    built_at = getattr(profile, "built_at", "")
    seconds = parse_timeout_sec(params.get("lockwait_timeout"))
    if seconds is not None:
        summary = timeout_setting("lockwait_timeout", seconds, connection=connection_setting(params, "lockwait_timeout"))
        add("env.profile", "configuration", summary,
            metric="lockwait_timeout_seconds", value=seconds, objects=("lockwait_timeout",), ts=built_at)
    if include_statement_timeout:
        add_statement_timeout(add, profile)


def add_statement_timeout(add, profile):
    """保留非零 statement_timeout 配置上限供慢查询/锁等待解读引用。"""
    from ..env_profile.expectations import connection_setting, parse_timeout_sec, timeout_setting
    params = getattr(profile, "param_layer", None)
    stmt_sec = parse_timeout_sec(params.get("statement_timeout")) if params is not None else None
    if stmt_sec is not None and stmt_sec > 0:
        summary = timeout_setting("statement_timeout", stmt_sec, connection=connection_setting(params, "statement_timeout"))
        add("env.profile", "configuration", summary,
            metric="statement_timeout_seconds", value=stmt_sec, objects=("statement_timeout",),
            ts=getattr(profile, "built_at", ""))
