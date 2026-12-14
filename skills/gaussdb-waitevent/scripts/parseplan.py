"""解析 / 计划耗时的检查 —— 纯函数，不连库。

**为什么单独查这一项。** 原先的判定只看 CPU、数据 IO、网络发送和锁 / 轻量锁的占比。硬解析暴涨时（大量
不带绑定变量、只差常量的语句，或计划缓存成批失效），时间花在 PARSE_TIME / PLAN_TIME / REWRITE_TIME 上，
这几项哪一项都不单独越过上面的阈值，Findings 照样写「未发现越过阈值的问题」，读报告的人以为时间分布正常，
只能自己逐项比对数字才看得出来。

**三项可以相加。** dbtime 模块说明里实测成立的那条关系是
EXECUTION_TIME + PARSE_TIME + PLAN_TIME + REWRITE_TIME <= DB_TIME —— 解析、计划、改写是 DB_TIME 里互不重叠的阶段，
三项之和占 DB_TIME 的比例有意义；不成立的是 CPU / 数据 IO / 网络发送与 EXECUTION_TIME 之间的包含关系，这里不碰。

**两种触发。**
  · 三项合计占 DB_TIME 达到 SHARE_WARN —— 不论前一窗口是多少，这么多时间花在解析和生成计划上本身就不正常；
  · 合计占比不低于 JUMP_MIN_SHARE、且比前一窗口涨到 JUMP_FACTOR 倍以上 —— 平时只占零点几，突然涨上来，
    比绝对值更能说明发生了变化（前一窗口为 0 时按「从 0 涨上来」算）。
空闲窗口、跨重启的窗口不判（与 dbtime.gate 同一口径，空闲由调用方传入）。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from dataclasses import dataclass
from typing import Optional

from common.finding import Finding, Severity

DIM_DBTIME = "DB Time"
CODE = "DBTIME_PARSE_HEAVY"
STAGE_ITEMS = ("PARSE_TIME", "PLAN_TIME", "REWRITE_TIME")

# 阈值(比例,0.0~1.0)。改阈值只改这里。
SHARE_WARN = 0.10        # 三项合计占 DB_TIME 达到 10% 就报
JUMP_MIN_SHARE = 0.05    # 按倍数报的下限:合计占比本身不到 5% 时,涨多少倍都只是小数字之间的波动
JUMP_FACTOR = 5.0        # 比前一窗口涨到 5 倍以上


@dataclass(frozen=True)
class StageShare:
    """一个窗口里解析、计划、改写三项的合计与分项(比例都是占 DB_TIME)。"""
    share: float
    total_us: int
    parts: tuple        # ((stat_name, share), ...),顺序同 STAGE_ITEMS


def stage_share(bd) -> Optional[StageShare]:
    """从 dbtime.Breakdown 取三项。跨重启、DB_TIME 为 0、没有分项时返回 None(不判)。"""
    if bd is None or bd.restarted or bd.db_time_us <= 0 or not bd.items:
        return None
    by_name = {name: (delta, share) for name, delta, share in bd.items}
    present = [name for name in STAGE_ITEMS if name in by_name]
    if not present:
        return None
    total = sum(by_name[name][0] for name in present)
    parts = tuple((name, by_name[name][1]) for name in present)
    return StageShare(share=total / bd.db_time_us, total_us=total, parts=parts)


def _pct(ratio: float) -> str:
    return "%.1f%%" % (ratio * 100)


def _jump(cur: StageShare, prev: Optional[StageShare]) -> Optional[str]:
    """比前一窗口涨了多少;不够「暴涨」时返回 None。"""
    if prev is None or cur.share < JUMP_MIN_SHARE:
        return None
    if prev.share <= 0:
        return "前一窗口为 0"
    factor = cur.share / prev.share
    if factor < JUMP_FACTOR:
        return None
    return "前一窗口 %s，涨到约 %.0f 倍" % (_pct(prev.share), factor)


def _evidence(cur: StageShare, prev: Optional[StageShare], jump: Optional[str]) -> str:
    parts = "、".join("%s %s" % (name, _pct(share)) for name, share in cur.parts)
    head = "解析、计划、改写合计占 DB_TIME %s（%s，合计 %.1f 秒）" % (_pct(cur.share), parts, cur.total_us / 1e6)
    if jump:
        head += "；" + jump
    elif prev is not None:
        head += "；前一窗口 %s" % _pct(prev.share)
    return (head + "。时间花在解析和生成执行计划上，常见于大量只差常量、不带绑定变量的语句（每次都硬解析），"
            "或统计信息更新、DDL、参数变化后计划缓存成批失效。")


def judge(bd, prev_bd=None, idle: bool = False) -> list:
    """本窗口解析 / 计划耗时是否偏高。prev_bd 是时间上紧挨在前的窗口(没有给 None)。"""
    if idle:
        return []
    cur = stage_share(bd)
    if cur is None:
        return []
    prev = stage_share(prev_bd)
    jump = _jump(cur, prev)
    if cur.share < SHARE_WARN and jump is None:
        return []
    threshold = ">=%s，或比前一窗口涨到 %.0f 倍且不低于 %s" % (_pct(SHARE_WARN), JUMP_FACTOR, _pct(JUMP_MIN_SHARE))
    return [Finding(DIM_DBTIME, CODE, Severity.WARN, "PARSE+PLAN+REWRITE 占 DB_TIME",
                    _pct(cur.share), threshold, _evidence(cur, prev, jump))]
