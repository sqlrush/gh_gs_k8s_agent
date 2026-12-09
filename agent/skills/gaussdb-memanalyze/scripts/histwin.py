"""history 的时段回看:所问时段怎么算、那段时间的活跃会话(gs_asp 落表样本),以及读数时要注意什么。

2026-12-08(1.6.1):用户只说「大约多久之前报了内存不足」时,history 原来只列近一天按内存排的语句 ——
一阵「很多小内存会话」组成的冲高在单条语句排行里根本不冒头,近一天别的时刻的大内存语句反倒会被当成方向。时段模式改看三件那段时间留下了痕迹的事:
  · 活跃会话:gs_asp 落表样本按分钟、按应用(diag.asp_app_series),对之前同长的一段;
  · 连接:此刻还在的连接里,哪些是在那段时间建立的(histconn.py);
  · 语句:那段时间开始的语句各用了多少内存(histsql.py)。
dynamic_peak_memory 是实例启动以来的峰值、没有时间 —— 输出里明说,并指路去对照连接建立时间与 WDR 回滚。
时间一律按数据库所在时区。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import datetime as _dt
import statistics
from dataclasses import dataclass
from typing import Dict, List, Optional

from common import access, timewin
from model import DimResult, Finding, Severity, degraded
from thresholds import Thresholds
from util import f, summarize_err

ASP_SCRIPT = "diag.asp_app_series"
ASP_LIMIT = 2000                 # 每分钟每个应用一行:10 分钟 × 几十个应用,留足余量
DEFAULT_SPAN = "10m"
TIME_FMT = "%Y-%m-%d %H:%M:%S"
DIM_ACTIVE = "时段内的活跃会话"
_TOP_APPS = 3


@dataclass(frozen=True)
class Request:
    """命令行给的时段写法:--from/--to,或 --around [--span]。都没给就是不按时段。"""
    from_text: str = ""
    to_text: str = ""
    around: str = ""
    span: str = ""

    @property
    def empty(self) -> bool:
        return not (self.from_text or self.to_text or self.around or self.span)


@dataclass(frozen=True)
class Span:
    begin: _dt.datetime
    end: _dt.datetime

    def label(self) -> str:
        fmt = "%H:%M" if self.begin.date() == self.end.date() else "%m-%d %H:%M"
        return "%s–%s" % (self.begin.strftime("%m-%d %H:%M"), self.end.strftime(fmt))

    def params(self) -> Dict[str, str]:
        return {"begin_time": self.begin.strftime(TIME_FMT), "end_time": self.end.strftime(TIME_FMT)}


def _when(text: str, what: str, now: Optional[_dt.datetime]) -> _dt.datetime:
    if now is None and text.strip().lower().endswith("-ago"):
        raise ValueError("%s「%s」是相对此刻的写法,可取不到数据库时钟;请写成 YYYY-MM-DD HH:MM(数据库所在时区)"
                         % (what, text))
    return timewin.parse_time(text, what, now)


def resolve(req: Request, now: Optional[_dt.datetime]) -> Span:
    """命令行写法 → 时段。说不通就抛 ValueError(说清为什么),不猜。now 为 None 时只认绝对时间。"""
    if req.around and (req.from_text or req.to_text):
        raise ValueError("--around 与 --from/--to 只能二选一")
    if req.span and not req.around:
        raise ValueError("--span 只配 --around 用(以 --around 的时刻为中心,前后各一半)")
    if req.around:
        half = _dt.timedelta(seconds=timewin.parse_window(req.span or DEFAULT_SPAN) / 2.0)
        mid = _when(req.around, "--around 的时刻", now)
        begin, end = mid - half, mid + half
    else:
        if not req.from_text:
            raise ValueError("要给 --from(或 --around)")
        begin = _when(req.from_text, "开始时间", now)
        end = _when(req.to_text, "结束时间", now) if req.to_text else (now or begin)
    if begin >= end:
        raise ValueError("开始时间 %s 不早于结束时间 %s" % (begin.strftime(TIME_FMT), end.strftime(TIME_FMT)))
    if now is not None:
        if begin > now:
            raise ValueError("开始时间 %s 在此刻(%s)之后,那段时间还没发生"
                             % (begin.strftime(TIME_FMT), now.strftime(TIME_FMT)))
        end = min(end, now)
    return Span(begin, end)


def baseline(span: Span) -> Span:
    """对照段:紧挨在前面、同样长。"""
    width = span.end - span.begin
    return Span(span.begin - width, span.begin)


# ---------------------------------------------------------------- 活跃会话(gs_asp 落表样本)

def _per_minute(rows) -> Dict[str, Dict[str, float]]:
    """minute -> {应用: 每分钟平均活跃会话}。没有客户端会话的分钟(应用名为空、0 行)只占位。"""
    out: Dict[str, Dict[str, float]] = {}
    for r in rows:
        minute = str(r.get("minute_ts") or "")[:16]
        if not minute:
            continue
        apps = out.setdefault(minute, {})
        avg = f(r.get("avg_active"))
        if avg > 0:
            app = str(r.get("app_name") or "") or "（无应用名）"
            apps[app] = apps.get(app, 0.0) + avg
    return out


def _fetch(runner, span: Span) -> Dict[str, Dict[str, float]]:
    rows = runner.run(ASP_SCRIPT, {**span.params(), "datname": "", "limit": ASP_LIMIT})
    return _per_minute(rows or [])


def _apps_text(apps: Dict[str, float]) -> str:
    top = sorted(apps.items(), key=lambda kv: (-kv[1], kv[0]))[:_TOP_APPS]
    return "、".join("%s %.2f" % (app, avg) for app, avg in top) or "—"


def _surge(th: Thresholds, peak: float, base_med: Optional[float], minute: str, apps) -> List[Finding]:
    if base_med is None or peak < base_med * th.active_surge_ratio or peak - base_med < th.active_surge_min:
        return []
    top = max(apps.items(), key=lambda kv: (kv[1], kv[0]))[0] if apps else "?"
    return [Finding(
        DIM_ACTIVE, "MEM_WINDOW_ACTIVE_SURGE", Severity.WARN, "时段内活跃会话激增",
        "%.1f（%s）" % (peak, minute[11:16]), ">=%.0f× 对照段中位数" % th.active_surge_ratio,
        "%s 这一分钟平均活跃会话 %.1f，是之前同长时段每分钟中位数 %.1f 的 %.1f 倍，主要是 %s（%s）。"
        "活跃会话成倍堆高时，每个会话的执行内存、元数据缓存一起涨，动态内存会被推高"
        % (minute[11:16], peak, base_med, peak / base_med if base_med else 0.0, top, _apps_text(apps)))]


def _active_rows(series: Dict[str, Dict[str, float]]) -> List[list]:
    return [[minute[11:16], "%.1f" % sum(apps.values()), _apps_text(apps)] for minute, apps in sorted(series.items())]


def active_dim(runner, span: Span, th: Thresholds) -> DimResult:
    """所问时段的活跃会话走势,对之前同长的一段。取不到就降级并写清原因。"""
    try:
        cur = _fetch(runner, span)
        base = _fetch(runner, baseline(span))
    except access.QueryError as exc:
        return degraded(DIM_ACTIVE, "gs_asp 落表样本取不到(%s)" % summarize_err(exc))
    d = DimResult(dimension=DIM_ACTIVE, available=True, source="gs_asp 落表样本（%s）" % ASP_SCRIPT,
                  headers=["分钟", "平均活跃会话（合计）", "主要应用（平均活跃会话）"], rows=_active_rows(cur))
    if not d.rows:
        d.headline = "所问时段没有 gs_asp 落表样本"
        d.note = ("gs_asp 落表样本没有覆盖 %s（样本可能还在内存里没落表，或已过保留期），"
                  "不代表那段时间没有活跃会话。" % span.label())
        return d
    totals = {m: sum(a.values()) for m, a in cur.items()}
    minute = max(totals, key=lambda m: (totals[m], m))
    base_totals = [sum(a.values()) for a in base.values()]
    base_med = statistics.median(base_totals) if base_totals else None
    d.findings = _surge(th, totals[minute], base_med, minute, cur[minute])
    d.headline = ("所问时段 %s 每分钟平均活跃会话最高 %.1f（%s，主要是 %s）"
                  % (span.label(), totals[minute], minute[11:16], _apps_text(cur[minute])))
    if base_med is not None:
        d.headline += "；之前同长时段 %s 每分钟中位数 %.1f" % (baseline(span).label(), base_med)
    d.note = ("口径：gs_asp 落表样本按分钟平均的活跃会话，空闲连接不采样；"
              "看得出那几分钟谁在忙，看不出各会话当时用了多少内存。")
    return d


# ---------------------------------------------------------------- 读数提示

def guidance(span: Optional[Span]) -> List[str]:
    """history 的读数提示:峰值没有时间,该拿什么去对。"""
    peak = ("dynamic_peak_memory 是实例启动以来的最大值，没有时间：单凭它不能确定就是所问的那次冲高")
    if span is None:
        return [peak + "。要回看某段时间（例如报错前后几分钟），加 --from/--to 或 --around <时刻> [--span 10m]，"
                "会按时段列出那段时间的活跃会话、在那段时间建立的连接和语句内存。"]
    return [
        "所问时段 %s（数据库所在时区），对照段是之前同样长的 %s。" % (span.label(), baseline(span).label()),
        peak + "。把它和这段时间对上，请对照下面的「时段内建立的连接」「时段内的活跃会话」，以及覆盖这段时间的 "
        "WDR 快照对里的回滚次数（gaussdb-wdr collect 取不晚于起点、不早于终点的那对快照，与前一对比较；"
        "或 gaussdb-health --from <起点> --to <终点>）：连接集中建立、活跃会话堆高、回滚激增同时落在这段时间，"
        "才说明峰值多半出在这里。",
        "各会话当时用了多少内存、连接数与动态内存按分钟的走势都没有历史可查；这几项缺口要在结论里写明。",
    ]


def describe(span: Span) -> Dict[str, str]:
    base = baseline(span)
    return {"begin": span.begin.strftime(TIME_FMT), "end": span.end.strftime(TIME_FMT),
            "baseline_begin": base.begin.strftime(TIME_FMT), "baseline_end": base.end.strftime(TIME_FMT)}
