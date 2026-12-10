"""主机 CPU(操作系统口径):使用率、IOWAIT、LOAD —— 时段体检终点是此刻时给当前值(v1.6.2)。

**为什么要有。** 时段体检原来只有 CPU time 与「CPU 占 DB time」。试跑发现:用户问「CPU 一直 90% 以上」时,
报告里没有一个操作系统口径的使用率可作出处,读报告的人只能拿 CPU time ÷ 时长 ÷ 核数自己折算,
或把「CPU 占 DB time」(数据库时间里花在 CPU 上的比例)误读成 CPU 使用率。

**取数复用登录时就在用的 env.os_runtime(dbe_perf.os_runtime),不加白名单脚本。** 那里的 *_TIME 是开机以来
各 CPU 合计的累计值(百分之一秒),单取一次只能算出开机以来的平均 —— 所以取两次相减:时段体检一开始取一次、
采完时段数据再取一次,中间隔的就是体检本身的耗时,不必另外干等;隔得太短(不到 MIN_GAP_S)才补睡到够。
使用率 = Δ忙 ÷ (Δ忙 + Δ空闲 + ΔIOWAIT);LOAD 是 /proc/loadavg 的 1 分钟平均,取第二次的。

**只在终点是此刻时给**,且标明是「此刻」:它回答「现在 CPU 多忙」,不回答「那段时间里」——
os_runtime 没有历史,终点在过去时不给(不拿现在的值冒充当时的)。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional

from model import DIM_HOST, DimResult, Finding, Severity, degraded
from thresholds import Thresholds
from util import HINT_MARK, summarize_err, trunc

from common import access  # noqa: E402
from common.grmp.values import is_null  # noqa: E402

SCRIPT = "env.os_runtime"
# 两次取数至少隔多久(秒)。太短时百分之一秒的计数粒度与采样抖动会盖过真实的忙闲比例
MIN_GAP_S = 3.0
DB_TIME_NOTE = ("「CPU 占 DB time」是数据库时间里花在 CPU 上的比例，不是 CPU 使用率；"
                "问主机 CPU 使用率看本节的「主机 CPU 使用率」")


@dataclass(frozen=True)
class Sample:
    values: Dict[str, float]
    at: float                       # time.monotonic()
    error: str = ""


def _kv(rows) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for r in rows or []:
        if not isinstance(r, dict) or is_null(r.get("value")):
            continue
        try:
            out[str(r.get("name") or "").upper()] = float(r["value"])
        except (TypeError, ValueError):
            continue
    return out


def take(runner, clock: Callable[[], float] = time.monotonic) -> Sample:
    """取一次;取不到时带上原因(不抛)。"""
    try:
        rows = runner.run(SCRIPT, {})
    except access.QueryError as exc:
        return Sample(values={}, at=clock(), error=trunc(summarize_err(exc).partition(HINT_MARK)[0].strip(), 120))
    return Sample(values=_kv(rows), at=clock())


@dataclass(frozen=True)
class Usage:
    cpu_pct: float
    iowait_pct: float
    gap_s: float
    cpus: int
    load: Optional[float]


def usage(a: Sample, b: Sample) -> Optional[Usage]:
    """两次取数 → 使用率。缺列、计数器没涨或倒退(主机重启)时返回 None。纯函数。"""
    keys = ("BUSY_TIME", "IDLE_TIME", "IOWAIT_TIME")
    if not all(k in a.values and k in b.values for k in keys):
        return None
    busy, idle, iow = (b.values[k] - a.values[k] for k in keys)
    total = busy + idle + iow
    if min(busy, idle, iow) < 0 or total <= 0:
        return None
    return Usage(cpu_pct=100.0 * busy / total, iowait_pct=100.0 * iow / total, gap_s=max(0.0, b.at - a.at),
                 cpus=int(b.values.get("NUM_CPUS", 0)), load=b.values.get("LOAD"))


def finish(runner, first: Sample, th: Thresholds, sleep: Optional[Callable[[float], None]] = None,
           clock: Callable[[], float] = time.monotonic) -> DimResult:
    """第二次取数并给出维度。first 取不到时不再取第二次。sleep 默认在调用时取 time.sleep(单测可整体替换)。"""
    if first.error:
        return degraded(DIM_HOST, "主机 CPU 取不到（%s）" % first.error)
    wait = MIN_GAP_S - (clock() - first.at)
    if wait > 0:
        (sleep or time.sleep)(wait)
    second = take(runner, clock)
    if second.error:
        return degraded(DIM_HOST, "主机 CPU 取不到（%s）" % second.error)
    u = usage(first, second)
    if u is None:
        return degraded(DIM_HOST, "主机 CPU 算不出来（%s 缺忙 / 空闲时间，或两次之间计数器没涨）" % SCRIPT)
    return _dim(u, th)


def _load_text(u: Usage) -> str:
    if u.load is None:
        return "取不到"
    per = "，每个 CPU %.2f" % (u.load / u.cpus) if u.cpus > 0 else ""
    return "%.2f（%s 个 CPU%s）" % (u.load, u.cpus or "?", per)


def _dim(u: Usage, th: Thresholds) -> DimResult:
    rows = [["主机 CPU 使用率", "%.1f%%（操作系统口径，取数期间约 %.0f 秒的平均，%s 个 CPU 合计）"
             % (u.cpu_pct, u.gap_s, u.cpus or "?")],
            ["其中 IOWAIT", "%.1f%%" % u.iowait_pct],
            ["LOAD（1 分钟平均）", _load_text(u)],
            ["说明", DB_TIME_NOTE]]
    findings = []
    if u.cpu_pct > th.host_cpu_notice:
        sev, thr = ((Severity.WARN, th.host_cpu_warn) if u.cpu_pct > th.host_cpu_warn
                    else (Severity.NOTICE, th.host_cpu_notice))
        findings.append(Finding(DIM_HOST, "HOST_CPU_HIGH", sev, "主机 CPU 使用率（此刻）", "%.1f%%" % u.cpu_pct,
                                ">%.0f%%" % thr,
                                "dbe_perf.os_runtime 两次取数相减（约 %.0f 秒）：Δ忙 ÷ (Δ忙 + Δ空闲 + ΔIOWAIT)；"
                                "LOAD %s。是谁在用 CPU 看时段负载的 CPU time 与时段 Top SQL" % (u.gap_s, _load_text(u))))
    head = "主机 CPU 使用率 %.1f%%（操作系统口径）、IOWAIT %.1f%%、LOAD %s" % (u.cpu_pct, u.iowait_pct, _load_text(u))
    return DimResult(dimension=DIM_HOST, available=True, headers=["指标", "值"], rows=rows, findings=findings,
                     headline=head)
