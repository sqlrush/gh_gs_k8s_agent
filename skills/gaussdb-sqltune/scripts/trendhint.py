"""「现状与趋势」里变慢起点之后的下一步:计划对不上起点时,指向起点前后的负载对比。

起因:一条语句从某个时间点起持续变慢、执行计划却没变,原因多半在语句之外——起点前后新出现或变重的
负载(报表、批量、导数)在抢读盘、CPU 或缓存。报告只说「计划没变」,模型容易转去看最近几个窗口的整体负载,
把白天业务爬坡当成异常,错过起点前后新冒出来的那条语句;或者顺手给这条受害的语句提索引。
这里把起点换算成可以直接执行的对比命令;多出来的耗时主要是数据 IO 时,点明它多半是缓存被挤掉的受害者。
变慢起点的判定在 sqltrend.py;这里只做「读盘主导」这一条推断和排版。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import datetime as _dt
from typing import Optional, Tuple

from sqltrend import (CORRELATE_HOURS, HOUR_FMT, PlanChange, TrendReport, no_record_before_jump, onset_floor,
                      onset_hour, onset_point)

CMD_FMT = "%Y-%m-%d %H:%M"      # topsql / wdr 的 --from / --to 写法
WINDOW_HOURS = 2                # 起点前后各取这么长的一段对比
IO_SHARE = 0.5                  # 累计数据 IO 至少是「变慢后多出的耗时」的这么多,才说多出来的主要是读盘


def _t(hour: str) -> _dt.datetime:
    return _dt.datetime.strptime(hour, HOUR_FMT)


def plan_change_near(r: TrendReport, start: str) -> Optional[PlanChange]:
    """离变慢起点不超过 CORRELATE_HOURS 小时的第一个计划变化;没有 = None。"""
    for c in r.changes:
        if abs((_t(c.hour) - _t(start)).total_seconds()) <= CORRELATE_HOURS * 3600:
            return c
    return None


def plan_same_across(r: TrendReport) -> bool:
    """变慢最早可能开始的整点之前、之后都记下了执行,且这期间计划没有变过。"""
    floor = onset_floor(r)
    return (floor is not None and not r.changes and any(h.hour < floor for h in r.history)
            and any(h.hour >= floor for h in r.history))


def _plan_state(r: TrendReport) -> str:
    if not r.history:
        return "执行计划历史里没有这条语句的记录,比不了起点前后的计划"
    if no_record_before_jump(r):
        return "起点之前没有记下的执行,比不出计划有没有变"
    if plan_same_across(r):
        return "执行计划在起点前后没有变"
    return "执行计划的变化与起点对不上"


def _begin(r: TrendReport) -> _dt.datetime:
    """起点那一段的起始快照时刻(变慢就在它之后的那一段里开始);没记下快照时刻时退回 onset_floor 那个整点。
    快照不在整点(比如每小时第 53 分)时按整点取窗,topsql 按容忍去包整点,两段各会宽出一小时,
    「起点后」那段还会多带一个变慢前的小时;用快照时刻作边界就对齐了(1.6.2)。"""
    p = onset_point(r)
    try:
        return _dt.datetime.strptime(getattr(p, "since", "") or "", CMD_FMT)
    except ValueError:
        return _t(onset_floor(r))


def _windows(r: TrendReport):
    """起点那一段从它的起始快照时刻起:之后取 WINDOW_HOURS 小时包住起点,之前取同样长、紧挨着的一段。"""
    begin = _begin(r)
    span = _dt.timedelta(hours=WINDOW_HOURS)
    return [(begin - span).strftime(CMD_FMT), begin.strftime(CMD_FMT), (begin + span).strftime(CMD_FMT)]


def io_split(r: TrendReport) -> Optional[Tuple[float, float, float]]:
    """读盘主导(推断):(多出的耗时, 累计数据 IO, 每次平均 CPU),单位 ms;不是读盘主导或判不了 = None。
    趋势脚本只有次数与总耗时,拆分只能用 Current Stats 的累计值(同一个统计口径内自洽,不和趋势的次数混算):
      多出的耗时 = 累计耗时 − 累计次数 × 变慢前每次的耗时;
      累计数据 IO ≥ 多出耗时的 IO_SHARE —— 读盘够解释多出的大半;
      每次平均 CPU ≤ 变慢前每次的总耗时 —— CPU 没跟着涨上去(CPU 涨上去的慢法是另一回事,如走错索引)。"""
    s, onset = r.stats, (r.shift or r.jump)
    if s is None or onset is None or s.calls <= 0:
        return None
    extra = s.total_ms - s.calls * onset.baseline_ms
    cpu_per_call = s.cpu_ms / s.calls
    if extra <= 0 or s.io_ms < IO_SHARE * extra or cpu_per_call > onset.baseline_ms:
        return None
    return extra, s.io_ms, cpu_per_call


def _sec(ms: float) -> str:
    return "%.0f 秒" % (ms / 1000.0) if ms >= 10000 else "%.1f 秒" % (ms / 1000.0)


def _victim_line(r: TrendReport, plan_same: bool) -> str:
    split = io_split(r)
    if split is None:
        return ""
    extra, io, cpu = split
    base = (r.shift or r.jump).baseline_ms
    lead = "" if plan_same else "计划这边若查不出变化(没有相关的索引增删、统计信息变化),"
    return ("  **多出来的耗时主要是读盘**(推断,用 Current Stats 的累计值:按变慢前每次 %.1f ms 算多出约 %s,"
            "累计数据 IO %s,够解释多出的大半;每次平均 CPU %.1f ms,没超过变慢前每次的总耗时)。"
            "%s这条语句多半是缓存被别的大扫描挤掉的受害者:先用 `wdr.py collect --focus top-sql` "
            "看起点前后窗口的物理读冠军(按 SQL、按对象),找起点前后新出现的大扫描;**先别给这条语句加索引或改写**,"
            "要处理的是挤占缓存的那条。\n" % (base, _sec(extra), _sec(io), cpu, lead))


def _head(r: TrendReport, plan_same: bool) -> str:
    if plan_same:
        return ("执行计划在起点前后没有变,变慢多半来自这条语句之外——起点前后新出现或变重的负载"
                "在抢读盘、CPU 或缓存(新上线的报表、批量、导数等)。")
    return ("%s,计划这边和语句之外两头都要查:计划这边看起点前后的对象变更(gaussdb-changes:索引增删、统计信息)"
            "和同一张表上其他语句的历史计划用过的索引现在还在不在;语句之外看起点前后新出现或变重的负载"
            "(新上线的报表、批量、导数等)。" % _plan_state(r))


def next_step(r: TrendReport) -> str:
    """有变慢起点、且起点附近没有计划变化时给出下一步;否则空串(计划变化本身就是首要怀疑对象)。"""
    start = onset_hour(r)
    if start is None or plan_change_near(r, start) is not None:
        return ""
    before, onset, after = _windows(r)
    same = plan_same_across(r)
    return ("- 下一步(变慢起点是查原因的锚点):%s\n%s"
            "  对比起点前后两段同样长的窗口:`topsql.py --from '%s' --to '%s'` 与 `topsql.py --from '%s' --to '%s'`"
            "(按总耗时;也可 `--by cpu`),找起点后才上榜或明显变重的语句,QUERY 被截断的看它涉及哪些表;\n"
            "  读盘看 WDR:`wdr.py snaps --from '%s' --to '%s'` 选快照,起点前后各 `wdr.py collect --begin … --end …`,"
            "对比「物理读 Top 对象」与 Top SQL 的物理读。命令带上本次的 -c / --session。\n"
            % (_head(r, same), _victim_line(r, same), onset, after, before, onset, before, after))
