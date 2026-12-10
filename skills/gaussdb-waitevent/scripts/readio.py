"""读盘类等待(数据文件读)的检查 —— 纯函数,不连库(1.6.2)。

**为什么单独查。** 原先只有 DATA_IO_TIME 占 DB_TIME 达到 30% 才报 IO 问题。读盘变多、变慢的窗口里,
DATA_IO_TIME 常常还没到这条线,但数据文件读这一类等待已经排到等待事件的前几名、或比前一窗口涨了好几倍;
Findings 写「未发现越过阈值的问题」,下一步也就不会指向按物理读排名的 SQL。

**三种触发(门槛都是下面的常量)。**
  · 读盘类等待合计占 DB_TIME 达到 SHARE_WARN;
  · 比紧挨着的前一窗口涨到 JUMP_FACTOR 倍以上,且本身不低于 JUMP_MIN_SHARE;
  · 在本窗口全部等待事件里排进前 TOP_RANK 名,且本身不低于 RANK_MIN_SHARE(空闲些的窗口里排第一的
    也可能只占零点几,没有意义)。
前两种是告警,只因排名靠前触发的是提示。空闲窗口、跨重启窗口不判;CPU 加读盘等待超过 DB_TIME 时
(等待统计含后台线程,和只算前台的 DB_TIME 口径不同)占比自相矛盾,也不判 —— 与 dbtime.gate 同一口径。

和昨天同一时段比:昨天那一段只取了时间模型(没有逐个事件),按 DATA_IO_TIME 的倍数给一句提示(yesterday_hint)。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from typing import Optional

from common.finding import Finding, Severity
from common.grmp.values import as_int

DIM_DBTIME = "DB Time"
CODE = "WAIT_DATAFILE_READ"
# 数据文件读这一类等待事件(按事件名,不分大小写)
READ_EVENTS = ("datafileread", "datafileprefetch")

# 门槛(比例 0.0~1.0 / 名次 / 倍数)。改门槛只改这里。
SHARE_WARN = 0.10        # 读盘类等待合计占 DB_TIME 达到 10%
JUMP_FACTOR = 2.0        # 比前一窗口(或昨天同一时段的 DATA_IO_TIME)涨到 2 倍以上
JUMP_MIN_SHARE = 0.03    # 按倍数报的下限
TOP_RANK = 3             # 在本窗口等待事件里排进前 3 名
RANK_MIN_SHARE = 0.05    # 按名次报的下限:排进前几名但只占几个百分点的,多是别的瓶颈下的背景读盘
_OVERLAP_SLACK = 0.05    # CPU + 读盘等待超过 DB_TIME 的部分在这以内算舍入

_MECHANISM = ("读盘多常见于大范围扫描冷数据、某条语句的执行计划变成大范围扫描、缓存命中率下降；"
              "读盘多、耗时长的语句也可能是缓存被别的大扫描挤掉的受害者，要先对照物理读冠军再下结论。")


def is_read(row) -> bool:
    return str(row.get("event") or "").strip().lower() in READ_EVENTS


def read_us(events) -> int:
    return sum(as_int(r.get("wait_us")) for r in events or () if is_read(r))


def best_rank(events) -> Optional[int]:
    """读盘类事件在本窗口全部等待事件里(按 wait_us 从大到小)的最好名次,从 1 起;没有时 None。"""
    ordered = sorted(events or (), key=lambda r: -as_int(r.get("wait_us")))
    return next((i for i, r in enumerate(ordered, 1) if is_read(r)), None)


def _cpu_share(bd) -> float:
    return {name: share for name, _, share in bd.items}.get("CPU_TIME", 0.0)


def _usable(bd, idle: bool) -> bool:
    return bd is not None and not bd.restarted and bd.db_time_us > 0 and not idle


def _jump(cur: float, prev_share: Optional[float]) -> Optional[str]:
    if prev_share is None or cur < JUMP_MIN_SHARE:
        return None
    if prev_share <= 0:
        return "前一窗口没有读盘类等待"
    factor = cur / prev_share
    return "前一窗口 %.1f%%，涨到约 %.1f 倍" % (prev_share * 100, factor) if factor >= JUMP_FACTOR else None


def _prev_share(prev_bd, prev_events) -> Optional[float]:
    if prev_bd is None or prev_bd.restarted or prev_bd.db_time_us <= 0:
        return None
    return read_us(prev_events) / prev_bd.db_time_us


def _threshold() -> str:
    return ("合计 >=%.0f%%，或比前一窗口涨到 %.0f 倍且不低于 %.0f%%，或排进等待事件前 %d 名且不低于 %.0f%%"
            % (SHARE_WARN * 100, JUMP_FACTOR, JUMP_MIN_SHARE * 100, TOP_RANK, RANK_MIN_SHARE * 100))


def judge(bd, events, prev_bd=None, prev_events=None, idle: bool = False) -> list:
    """返回 0 或 1 条 Finding。prev_* 是紧挨在前的窗口;没有时只按占比和名次判。"""
    if not _usable(bd, idle):
        return []
    us = read_us(events)
    share = us / bd.db_time_us
    if us <= 0 or _cpu_share(bd) + share > 1.0 + _OVERLAP_SLACK:
        return []
    rank = best_rank(events)
    jump = _jump(share, _prev_share(prev_bd, prev_events))
    ranked = rank is not None and rank <= TOP_RANK and share >= RANK_MIN_SHARE
    if share < SHARE_WARN and jump is None and not ranked:
        return []
    severity = Severity.WARN if share >= SHARE_WARN or jump else Severity.NOTICE
    evidence = ("读盘类等待（数据文件读）合计 %.1f 秒，占 DB_TIME %.1f%%，在本窗口等待事件里排第 %d%s。%s"
                % (us / 1e6, share * 100, rank or 0, ("；" + jump) if jump else "", _MECHANISM))
    return [Finding(DIM_DBTIME, CODE, severity, "读盘类等待占 DB_TIME", "%.1f%%" % (share * 100),
                    _threshold(), evidence)]


def _io_rate(bd, secs: Optional[float]) -> Optional[float]:
    value = {name: delta for name, delta, _ in bd.items}.get("DATA_IO_TIME")
    if value is None:
        return None
    return value / secs if secs else float(value)


def yesterday_hint(bl, wdr_cmd: str, topsql_cmd: str) -> str:
    """本窗口的 DATA_IO_TIME 比昨天同一时段涨到 JUMP_FACTOR 倍以上、且占比不低于 JUMP_MIN_SHARE 时给一句;否则空串。"""
    if bl is None or bl.bd is None or not _usable(bl.today_bd, False):
        return ""
    today, yday = _io_rate(bl.today_bd, bl.today_s), _io_rate(bl.bd, bl.seconds)
    share = {name: s for name, _, s in bl.today_bd.items}.get("DATA_IO_TIME", 0.0)
    if today is None or yday is None or share < JUMP_MIN_SHARE:
        return ""
    if yday > 0 and today / yday < JUMP_FACTOR:
        return ""
    ratio = "昨天同一时段为 0" if yday <= 0 else "约为昨天同一时段的 %.1f 倍" % (today / yday)
    return ("> 本窗口数据 IO 耗时（DATA_IO_TIME，占 DB_TIME %.1f%%）%s：看 WDR 窗口 SQL 排名 %s"
            "（带每条 SQL 的物理读与物理读冠军），以及同一时段自身耗时最长的 SQL %s。%s\n"
            % (share * 100, ratio, wdr_cmd, topsql_cmd, _MECHANISM))
