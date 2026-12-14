"""Trend verdict for watch mode (pure functions).

Distinguishing a leak from a spike is a numeric judgement, so the script makes
it — not the LLM:

    leak   memory climbed and stayed up            -> something is not releasing
    spike  memory climbed then fell back           -> one big query, already over
    rising small in percent, but climbing steadily at a real absolute rate
                                                   -> still going up; leak or a spike's
                                                      rising edge can't be told yet
    flat   never rose meaningfully                 -> no incident in this window

1.6.2:只按百分比判时,大实例上每分钟稳定涨几百 MB、窗口里只涨了一两个百分点,会被判成 flat。
知道采样间隔时再看绝对增速(大部分间隔都在涨、平均每分钟涨幅过门槛 → rising),并估算到上限还要多久。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from model import DIM_INSTANCE, Finding, Severity
from thresholds import Thresholds
from util import pct

LEAK = "leak"
SPIKE = "spike"
RISING = "rising"
FLAT = "flat"
INSUFFICIENT = "insufficient"

MIN_SAMPLES = 3
MIN_WINDOW_S = 60.0          # 采样总时长短于这个,判趋势偏短(只提示,不改判定)


def _rate_per_min(xs: list, interval_s: float):
    """平均每分钟涨多少 MB;不知道间隔时返回 None。"""
    if not interval_s or interval_s <= 0 or len(xs) < 2:
        return None
    return (xs[-1] - xs[0]) / (interval_s * (len(xs) - 1)) * 60.0


def _ups(xs: list) -> int:
    return sum(1 for a, b in zip(xs, xs[1:]) if b > a)


def _is_rising(xs: list, rate, th: Thresholds) -> bool:
    steady = _ups(xs) >= th.trend_rise_steady_ratio * (len(xs) - 1)
    return rate is not None and rate >= th.trend_rise_mb_per_min and steady


def _rate_text(xs: list, rate, interval_s: float, limit_mb: float) -> str:
    if rate is None:
        return ""
    span = interval_s * (len(xs) - 1)
    text = "；平均每分钟 %+.0f MB（%d 个间隔里 %d 个在涨，采样共 %.0f 秒" % (rate, len(xs) - 1, _ups(xs), span)
    text += "，偏短，判趋势建议采样 1 分钟以上）" if span < MIN_WINDOW_S else "）"
    if rate > 0 and limit_mb and limit_mb > xs[-1]:
        text += "；按这个速度约 %.0f 分钟到动态内存上限 %.0f MB" % ((limit_mb - xs[-1]) / rate, limit_mb)
    return text


def analyze(samples, th: Thresholds, interval_s: float = 0.0, limit_mb: float = 0.0) -> tuple[str, str]:
    """Classify a series of memory readings (MB). Returns (verdict, detail).

    interval_s / limit_mb 可选:给了采样间隔才看绝对增速(rising),给了上限才估算到上限的时间。"""
    xs = [float(s) for s in samples]
    if len(xs) < MIN_SAMPLES:
        return INSUFFICIENT, (
            f"仅 {len(xs)} 个采样点，至少需要 {MIN_SAMPLES} 个才能判定趋势"
        )

    first, last, peak = xs[0], xs[-1], max(xs)
    peak_growth = pct(peak - first, first) if first else 0.0
    drop_from_peak = pct(peak - last, peak) if peak else 0.0
    net_growth = pct(last - first, first) if first else 0.0

    rate = _rate_per_min(xs, interval_s)
    detail = (
        f"起始 {first:.0f} MB → 峰值 {peak:.0f} MB → 末次 {last:.0f} MB"
        f"（峰值增长 {peak_growth:.1f}%，自峰值回落 {drop_from_peak:.1f}%）"
    ) + _rate_text(xs, rate, interval_s, limit_mb)

    if peak_growth >= th.trend_flat_pct and drop_from_peak >= th.trend_fallback_pct:
        return SPIKE, detail
    if peak_growth >= th.trend_flat_pct and net_growth >= th.trend_flat_pct:
        return LEAK, detail
    return (RISING if _is_rising(xs, rate, th) else FLAT), detail


def _rising_finding(xs: list, detail: str, interval_s: float, th: Thresholds) -> Finding:
    rate = _rate_per_min(xs, interval_s) or 0.0
    return Finding(
        dimension=DIM_INSTANCE, code="MEM_TREND_RISING", severity=Severity.WARN,
        metric="动态内存趋势", value=f"每分钟 {rate:+.0f} MB",
        threshold=(f"每分钟涨 >= {th.trend_rise_mb_per_min:.0f} MB，"
                   f"且 >= {th.trend_rise_steady_ratio * 100:.0f}% 的采样间隔在涨"),
        evidence=detail + "；采样期间一直在涨、没有回落：按百分比看不大，但绝对增速不小，不能说成「内存稳定」。"
                          "单看趋势还判不出是泄漏还是一次尖峰的上升段 —— 用 snapshot 看此刻占内存最多的会话与语句："
                          "内存落在某个 active 会话的排序 / 哈希这类执行器内存上，就是那条语句在干活、不是泄漏，"
                          "语句结束或取消后会释放；还要看走势就加大 --count 延长采样，或过几分钟再跑一次 watch",
    )


def finding(samples, th: Thresholds, interval_s: float = 0.0, limit_mb: float = 0.0):
    """The Finding a trend verdict warrants, or None when nothing happened."""
    verdict, detail = analyze(samples, th, interval_s, limit_mb)
    if verdict in (FLAT, INSUFFICIENT):
        return None

    xs = [float(s) for s in samples]
    if verdict == RISING:
        return _rising_finding(xs, detail, interval_s, th)
    net_growth = pct(xs[-1] - xs[0], xs[0]) if xs[0] else 0.0

    if verdict == LEAK:
        sev = (Severity.CRITICAL if net_growth >= th.trend_leak_critical_pct
               else Severity.WARN)
        return Finding(
            dimension=DIM_INSTANCE, code="MEM_TREND_LEAK", severity=sev,
            metric="动态内存趋势", value=f"净增长 {net_growth:.1f}%",
            threshold=f">{th.trend_flat_pct:.0f}% 且未回落",
            evidence=detail + "；内存持续上升且未回落：先看是哪些应用的长连接一直不断开、会话 / 对象数是否在涨"
                     "（gaussdb-health 的连接与会话来源），多是连接池与业务用法引起的",
        )

    return Finding(
        dimension=DIM_INSTANCE, code="MEM_TREND_SPIKE", severity=Severity.NOTICE,
        metric="动态内存趋势", value=f"峰值后回落",
        threshold=f"自峰值回落 >{th.trend_fallback_pct:.0f}%",
        evidence=detail + "；尖峰后已回落，指向单次大查询而非泄漏",
    )
