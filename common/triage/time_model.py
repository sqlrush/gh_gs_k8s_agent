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
# 窗口模式有基线时(rebase_on_baseline)主瓶颈那条证据的指标名:值是故障段该类耗时,基线是基线段该类耗时
SHIFT_METRIC = "dominant_wait_delta_ms"
# 只来自 instance_time 的类别:基线段缺这一项说明没取全,不能当 0 相减(等待类缺项是基线里没有等待,按 0)
_TIME_ONLY_CLASSES = frozenset({"CPU", "NETWORK"})


@dataclass(frozen=True)
class BaselineShift:
    """窗口模式有基线时:相对基线涨得最多的一类耗时(按增量判出的主瓶颈),以及按份额原本判出的那一类。"""
    wait_class: str
    cur_ms: float
    base_ms: float
    delta_ms: float
    ratio: Optional[float] = None            # 故障段 / 基线段;基线段为 0 时为 None
    delta_share_pct: Optional[float] = None  # 占数据库总耗时增量的比例;总耗时没涨或口径对不上时为 None
    share_class: str = ""                    # 按份额最大判出的类别
    share_pct: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {"wait_class": self.wait_class, "cur_ms": self.cur_ms, "base_ms": self.base_ms,
                "delta_ms": self.delta_ms, "ratio": self.ratio, "delta_share_pct": self.delta_share_pct,
                "share_class": self.share_class, "share_pct": self.share_pct}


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
    # 窗口模式有基线时(rebase_on_baseline):主瓶颈按相对基线的增量判出的依据;两段快照号供摘要拼时段对比命令
    baseline_shift: Optional[BaselineShift] = None
    window_snaps: Tuple[int, ...] = ()
    baseline_snaps: Tuple[int, ...] = ()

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
            "baseline_shift": self.baseline_shift.to_dict() if self.baseline_shift else None,
            "window_snaps": list(self.window_snaps),
            "baseline_snaps": list(self.baseline_snaps),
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
    if rise_len >= 2 and vals[rise_start] <= low_thr:
        return "gradual", clean[rise_start][0], ratio
    # 兜底(v1.7.0):阶跃后进入带噪声的平台期,最大值常落在平台中段;爬升段起点已在高位的,也只是平台里的起伏。
    # 两种都从最大值往回走到高位段的第一点,不报最大值那一分钟(原先把 17:22 的阶跃报成 17:31)
    return "sudden", clean[_high_start(vals, peak_idx, low_thr)][0], ratio


def _high_start(vals: Sequence[float], peak_idx: int, low_thr: float) -> int:
    """从最大值往回,连续高于回落阈值 low_thr 的那一段的第一点。"""
    idx = peak_idx
    while idx > 0 and vals[idx - 1] > low_thr:
        idx -= 1
    return idx


def bucket_onset(points: Sequence[Tuple[str, float]]) -> Tuple[str, str, float]:
    """按时刻排好的一串采样点(分钟桶、监控曲线的点)的发作形状:(shape, onset_ts, peak_to_baseline_ratio)。

    判定规则就是 detect_onset_shape,只多一处:渐变拐点它给的是「爬升前最后一个低点」,而这类序列的每个点
    代表从该时刻起的一段(分钟桶按起点记时),开始升高的是下一个点 —— 改报下一个点,即第一个偏离基线的时刻。
    首诊用分钟级活跃会话补拐点(winsnap.refine_onset)与巡检拐点定位(common/inspect/onset.py)共用这一个函数。"""
    shape, ts, ratio = detect_onset_shape(points)
    if shape == "gradual":
        stamps = [str(m or "") for m, _ in points]
        if ts in stamps and stamps.index(ts) + 1 < len(stamps):
            ts = stamps[stamps.index(ts) + 1]
    return shape, ts, ratio


def counter_deltas(rows: Sequence[Mapping[str, Any]], value_key: str) -> Tuple[List[Tuple[str, float]], bool]:
    """累计计数(快照序列)换成相邻两点的增量序列,以及有没有计数倒退(倒退时序列为空,不拿重置后的值相减)。
    与时间模型的 WDR 负载序列同一口径(时刻取 end_ts,没有时取 start_ts)。"""
    return _series_deltas(rows, value_key)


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


def _buckets(stats_ms, waits_ms):
    """主瓶颈的候选类别及其耗时(毫秒);取不到的为 None。IO 取数据 IO 时间与 IO 等待中较大的一项。"""
    buckets = {
        "LOCK_EVENT": waits_ms.get("LOCK_EVENT"),
        "LWLOCK_EVENT": waits_ms.get("LWLOCK_EVENT"),
        "IO_EVENT": stats_ms.get("DATA_IO_TIME"),
        "CPU": stats_ms.get("CPU_TIME"),
        "NETWORK": stats_ms.get("NET_SEND_TIME"),
    }
    if "IO_EVENT" in waits_ms:
        buckets["IO_EVENT"] = max(buckets["IO_EVENT"] or 0.0, waits_ms["IO_EVENT"])
    return buckets


def _dominant_wait(stats_ms, waits_ms, counters_decreased):
    buckets = _buckets(stats_ms, waits_ms)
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


def _class_ms(time_rows, wait_rows):
    """一段窗口各类耗时(毫秒)与数据库总耗时;计数倒退或取不到数据库总耗时时为 None。"""
    stats_ms, time_decreased, _ = _parse_instance_time(time_rows)
    waits_ms, _, waits_decreased = _parse_wait_events(wait_rows)
    db_ms = stats_ms.get("DB_TIME")
    if time_decreased or waits_decreased or not db_ms:
        return None
    return {key: value for key, value in _buckets(stats_ms, waits_ms).items() if value is not None}, db_ms


def _rises(cur, base):
    """各类相对基线的正增量。等待类在基线里缺项按 0(基线段没有这类等待);只来自 instance_time 的类别缺项不比。"""
    rises = {}
    for key, value in cur.items():
        if key not in base and key in _TIME_ONLY_CLASSES:
            continue
        delta = round(value - base.get(key, 0.0), 2)
        if delta > 0:
            rises[key] = delta
    return rises


def rebase_on_baseline(tm, cur_time_rows, cur_wait_rows, base_time_rows, base_wait_rows, *, window=(), baseline=()):
    """窗口模式有基线时，主瓶颈改按「相对基线的增量」判。

    份额最大的类别可能平时就那么大(例如 CPU 一直占大头),相对基线涨得最多的那一类才是这段时间多出来的耗时。
    两段按累计量直接相减(基线是紧挨在前、快照个数相同的一段,与 diagnose.py compare 的等待类增量同一口径)。
    任一段取不全、计数倒退、或数据库总耗时没有比基线显著上涨(不到 _SIGNIFICANT_INCREASE_RATIO 倍,
    这段时间并不比平时忙,哪类多了一点也只是噪声)时，主瓶颈照旧按份额，只记下两段快照号。
    返回新对象，不改原对象。"""
    tm = replace(tm, window_snaps=tuple(window), baseline_snaps=tuple(baseline))
    if tm.source_kind != "measured" or tm.counters_decreased:
        return tm
    cur, base = _class_ms(cur_time_rows, cur_wait_rows), _class_ms(base_time_rows, base_wait_rows)
    if cur is None or base is None:
        return tm
    (cur_ms, cur_db), (base_ms, base_db) = cur, base
    rises = _rises(cur_ms, base_ms)
    if not rises or cur_db < base_db * _SIGNIFICANT_INCREASE_RATIO:
        return tm
    dom = max(sorted(rises), key=rises.get)
    db_rise = cur_db - base_db
    shift = BaselineShift(
        wait_class=dom, cur_ms=round(cur_ms[dom], 2), base_ms=round(base_ms.get(dom, 0.0), 2), delta_ms=rises[dom],
        ratio=round(cur_ms[dom] / base_ms[dom], 2) if base_ms.get(dom) else None,
        delta_share_pct=round(100 * rises[dom] / db_rise, 1) if 0 < rises[dom] <= db_rise else None,
        share_class=tm.dominant_wait_class, share_pct=tm.dominant_pct,
    )
    share = round(100 * cur_ms[dom] / cur_db, 1) if cur_ms[dom] <= cur_db else None
    return replace(tm, dominant_wait_class=dom, dominant_pct=share, baseline_shift=shift)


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


IO_MAJORITY_PCT = 50.0      # 此刻采样里等读写的会话占活跃会话到这个比例才改判主导等待类为 IO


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
    io_waiting: Optional[int] = None,
) -> TimeModelSummary:
    """实时比例只使用同次会话快照计数。事务年龄与语句运行年龄不能换算成锁等待耗时。
    io_waiting:同次采样里等读写的活跃会话数;占活跃会话的一半以上、又比等锁的多时主导等待类按 IO 判
    (锁链照样作独立候选,等锁占比照旧记在证据里),不再一见锁边就判锁。零星几个等读写的(背景噪声)不改判。"""
    if tm.db_time_ms is not None or tm.dominant_pct is not None:
        return tm
    if lock_edge_count <= 0 or (root_count <= 0 and not has_cycle):
        return replace(tm, realtime_active_sessions=active_sessions, realtime_waiting_sessions=total_waiters)
    valid = active_sessions is not None and total_waiters is not None and 0 < total_waiters <= active_sessions
    io_more = (io_waiting is not None and total_waiters is not None and active_sessions is not None
               and io_waiting > total_waiters and io_waiting * 100.0 >= IO_MAJORITY_PCT * active_sessions)
    return replace(tm, source_kind="derived", dominant_wait_class="IO_EVENT" if io_more else "LOCK_EVENT",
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
        if tm.baseline_shift is not None:
            shift = tm.baseline_shift
            add("triage.time_model", "time_model", shift_text(tm), metric=SHIFT_METRIC, value=shift.cur_ms,
                baseline=shift.base_ms, contribution_pct=shift.delta_share_pct)
        elif tm.dominant_pct is None:
            add("triage.time_model", "time_model", "快照区间数据库总耗时 %.1f ms" % tm.db_time_ms,
                metric="db_time_ms", value=tm.db_time_ms)
        else:
            add("triage.time_model", "time_model",
                "主瓶颈类 %s 占 %.1f%%（数据库总耗时 %.1f ms）"
                % (tm.dominant_wait_class, tm.dominant_pct, tm.db_time_ms),
                metric="dominant_wait_pct", value=tm.dominant_pct, contribution_pct=tm.dominant_pct)


def _snap_span(tm) -> str:
    cur, base = tuple(tm.window_snaps), tuple(tm.baseline_snaps)
    if len(cur) != 2 or len(base) != 2:
        return ""
    return "（故障段快照 %d→%d vs 基线段快照 %d→%d）" % (*cur, *base)


def shift_text(tm) -> str:
    """按相对基线的增量判出的主瓶颈一句话:两段该类耗时、增量、倍数;份额最大的类别不同时一并写明。"""
    shift = tm.baseline_shift
    ratio = "，为基线的 %.1f 倍" % shift.ratio if shift.ratio else "，基线段没有这类耗时"
    part = "，占数据库总耗时增量的 %.1f%%" % shift.delta_share_pct if shift.delta_share_pct is not None else ""
    other = ""
    if shift.share_class and shift.share_class not in (shift.wait_class, "OTHER"):
        pct = "（占 %.1f%%）" % shift.share_pct if shift.share_pct is not None else ""
        other = "；份额最大的是 %s%s，但相对基线涨得不如它多" % (shift.share_class, pct)
    return ("主瓶颈按相对基线的增量判%s：涨得最多的是 %s，故障段 %.1f ms vs 基线段 %.1f ms（增加 %.1f ms%s%s）%s；"
            "故障段数据库总耗时 %.1f ms" % (_snap_span(tm), shift.wait_class, shift.cur_ms, shift.base_ms,
                                     shift.delta_ms, ratio, part, other, tm.db_time_ms))


def add_lock_timeout(add, profile, *, include_statement_timeout: bool = False):
    """保留以实际建档时间采得的锁超时参数(及可选的非零单句超时参数)。空值不写入台账。"""
    from ..env_profile.expectations import connection_setting, parse_timeout_sec, timeout_setting
    params = getattr(profile, "param_layer", None)
    if params is None:
        return
    from .obs_clock import db_ts
    built_at = db_ts(getattr(profile, "built_at", ""), profile)   # 建档时刻按库钟点写,与台账其余条目同一口径
    seconds = parse_timeout_sec(params.get("lockwait_timeout"))
    if seconds is not None:
        summary = timeout_setting("lockwait_timeout", seconds, connection=connection_setting(params, "lockwait_timeout"))
        add("env.profile", "configuration", summary,
            metric="lockwait_timeout_seconds", value=seconds, objects=("lockwait_timeout",), ts=built_at)
    if include_statement_timeout:
        add_statement_timeout(add, profile)


# 空闲事务超时与会话超时(v1.7.2 rc9):照 lockwait_timeout 的写法记进台账,值为 0 也记(0 表示没开),写作时就知道
# 这两个值本次读到了,不写「本次未核对」。(参数名, 值没带单位时的默认单位),与 env_profile.sampled_timeouts 同一口径
SESSION_TIMEOUTS = (("idle_in_transaction_session_timeout", "ms"), ("session_timeout", "s"))
# 台账里记超时配置上限的几项(env.profile 来源):证据门把它们当配置上限,不当别的对象的读数
TIMEOUT_METRICS = ("lockwait_timeout_seconds", "statement_timeout_seconds",
                   *("%s_seconds" % name for name, _unit in SESSION_TIMEOUTS))


def add_session_timeouts(add, profile):
    """保留以实际建档时间采得的空闲事务超时、会话超时;读不到(参数层没有这一项)的不写,0 照写。"""
    from ..env_profile.expectations import connection_setting, parse_timeout_sec, timeout_setting
    from .obs_clock import db_ts
    params = getattr(profile, "param_layer", None)
    if params is None:
        return
    built_at = db_ts(getattr(profile, "built_at", ""), profile)
    for name, unit in SESSION_TIMEOUTS:
        seconds = parse_timeout_sec(params.get(name), unit)
        if seconds is None:
            continue
        summary = timeout_setting(name, seconds, connection=connection_setting(params, name))
        add("env.profile", "configuration", summary,
            metric="%s_seconds" % name, value=seconds, objects=(name,), ts=built_at)


def session_timeout_items(rows):
    """台账里 add_session_timeouts 记下的那两项(空闲事务超时、会话超时)。"""
    metrics = {"%s_seconds" % name for name, _unit in SESSION_TIMEOUTS}
    return [it for it in rows if it.source == "env.profile" and it.metric in metrics]


def add_statement_timeout(add, profile):
    """保留非零 statement_timeout 配置上限供慢查询/锁等待解读引用。"""
    from ..env_profile.expectations import connection_setting, parse_timeout_sec, timeout_setting
    from .obs_clock import db_ts
    params = getattr(profile, "param_layer", None)
    stmt_sec = parse_timeout_sec(params.get("statement_timeout")) if params is not None else None
    if stmt_sec is not None and stmt_sec > 0:
        summary = timeout_setting("statement_timeout", stmt_sec, connection=connection_setting(params, "statement_timeout"))
        add("env.profile", "configuration", summary,
            metric="statement_timeout_seconds", value=stmt_sec, objects=("statement_timeout",),
            ts=db_ts(getattr(profile, "built_at", ""), profile))
