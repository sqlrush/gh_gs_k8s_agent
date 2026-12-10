"""memanalyze thresholds (immutable; every deterministic finding cites one)."""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from dataclasses import dataclass


@dataclass(frozen=True)
class Thresholds:
    # L1 instance: dynamic memory used, as a % of max_dynamic_memory
    dyn_notice_pct: float = 70.0
    dyn_warn_pct: float = 80.0
    dyn_critical_pct: float = 90.0
    # Peak reached this % while current usage is back under dyn_notice_pct:
    # the spike already happened and is over. Saying nothing would hide it.
    peak_fallback_pct: float = 80.0
    # other_used_memory as a % of process_used_memory (unmanaged / 3rd-party)
    other_pct_notice: float = 20.0

    # L2 contexts
    context_pct_warn: float = 15.0      # one context's share of all context memory
    context_frag_pct: float = 50.0      # free/total ratio -> fragmentation
    context_frag_min_mb: float = 100.0  # ignore fragmentation on tiny contexts

    # L3 sessions
    session_hog_mb: float = 1024.0      # one session's peak memory
    idle_xact_mem_mb: float = 256.0     # idle-in-transaction still holding memory

    # L4 SQL / L5 operator
    spill_warn_mb: float = 1024.0       # spilled to disk -> work_mem too small
    estimate_dev_ratio: float = 10.0    # actual peak / estimated memory
    rows_dev_ratio: float = 10.0        # tuple_processed / estimated_rows
    skew_warn_pct: float = 50.0         # memory_skew_percent across DNs

    # history 时段回看(histwin / histconn):活跃会话比对照段中位数高这么多倍、且至少多这么多才算激增;
    # 一个应用在所问时段里建立的连接至少这么多条才算集中建连
    active_surge_ratio: float = 3.0
    active_surge_min: float = 50.0
    conn_burst_min: int = 50

    # watch / trend
    trend_flat_pct: float = 10.0        # peak growth below this -> flat, no verdict
    trend_fallback_pct: float = 30.0    # drop from peak above this -> spike
    trend_leak_critical_pct: float = 100.0   # doubled over the window -> CRITICAL
    # 百分比不大但绝对增速不小(1.6.2):平均每分钟涨这么多 MB,且这么大比例的采样间隔在涨 -> rising
    trend_rise_mb_per_min: float = 100.0
    trend_rise_steady_ratio: float = 0.8


def default_thresholds() -> Thresholds:
    return Thresholds()
