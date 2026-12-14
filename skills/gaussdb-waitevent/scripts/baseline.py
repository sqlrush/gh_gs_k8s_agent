"""最近一个窗口与「昨天同一时段」并列(1.6.2)。

**为什么要有。** 默认只列最近几个快照窗口,逐小时看。白天业务爬坡时 DB_TIME 一小时比一小时高几倍,
这是正常的日内规律;只拿前一小时作参照,很容易把爬坡读成「实例负载暴涨」,结论从这一步就定了型。
判断这一小时是否异常,参照物应该是昨天同一时段。

**怎么找。** 在最近的快照列表里,找起止时刻各自最接近「本窗口的起止 − 24 小时」的两个快照,
偏差不超过容忍值(TOLERANCE_MIN 与窗口长度的 TOLERANCE_FRACTION 取大)。两个窗口长度不同时按单位时间比。
找不到(快照保留期不够、列表回溯不到、附近没有快照)、跨过实例重启、取数失败,都如实写明,不报错、不硬比。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import datetime as dt
from dataclasses import dataclass, replace
from typing import Optional

import dbtime
import render

DAY = dt.timedelta(days=1)
TOLERANCE_MIN = dt.timedelta(minutes=10)
TOLERANCE_FRACTION = 0.25
TIME_SCRIPT = "waitevent.instance_time"
# 本窗口 / 昨天同一时段在这个范围内算「持平」
FLAT_BAND = 0.05
_COMPARE = ("DB_TIME", "CPU_TIME", "DATA_IO_TIME", "EXECUTION_TIME", "PARSE_TIME", "PLAN_TIME", "NET_SEND_TIME")
RAMP_NOTE = ("白天业务爬坡时，DB_TIME 一小时比一小时高是正常的日内规律：判断这一段是否异常，"
             "要和昨天同一时段比，不要只拿前一小时作参照。")


@dataclass(frozen=True)
class Baseline:
    today_label: str
    today_bd: object                       # dbtime.Breakdown
    today_s: Optional[float]
    pair: Optional[tuple] = None           # 昨天那对快照 (begin_id, end_id)
    label: str = ""
    bd: object = None
    seconds: Optional[float] = None
    note: str = ""                         # 比不了的原因;能比时为空串


def _nearest(snaps: tuple, target: dt.datetime, tol: dt.timedelta):
    timed = [s for s in snaps if s.at is not None]
    if not timed:
        return None
    best = min(timed, key=lambda s: abs(s.at - target))
    return best if abs(best.at - target) <= tol else None


def find_pair(snaps: tuple, b_at: Optional[dt.datetime], e_at: Optional[dt.datetime]):
    """返回 ((begin_snap, end_snap), 说明)。找不到时第一项是 None,说明写原因。"""
    if b_at is None or e_at is None or e_at <= b_at:
        return None, "本窗口的起止时刻取不到，没法对齐昨天同一时段"
    tol = max(TOLERANCE_MIN, (e_at - b_at) * TOLERANCE_FRACTION)
    want_b, want_e = b_at - DAY, e_at - DAY
    oldest = min((s.at for s in snaps if s.at is not None), default=None)
    if oldest is None or oldest - tol > want_b:
        reach = oldest.strftime("%m-%d %H:%M") if oldest else "（没有快照时刻）"
        return None, ("最近的快照最早只到 %s，回溯不到昨天同一时段（%s 起）——快照保留期不够，或快照间隔太密、"
                      "最近 %d 个快照覆盖不到一天" % (reach, want_b.strftime("%m-%d %H:%M"), len(snaps)))
    sb, se = _nearest(snaps, want_b, tol), _nearest(snaps, want_e, tol)
    if sb is None or se is None or se.id <= sb.id:
        return None, ("昨天同一时段（%s → %s）前后 %d 分钟内没有能配成一对的快照"
                      % (want_b.strftime("%m-%d %H:%M"), want_e.strftime("%H:%M"), int(tol.total_seconds() // 60)))
    return (sb, se), ""


def collect(runner, snaps: tuple, today) -> Baseline:
    """today 是最近那个窗口(waitevent.Window)。取不到昨天的数时 note 写原因,不抛异常。"""
    by_id = {s.id: s for s in snaps}
    tb, te = by_id.get(today.begin), by_id.get(today.end)
    base = Baseline(today.label, today.breakdown, today.seconds)
    pair, why = find_pair(snaps, tb.at if tb else None, te.at if te else None)
    if pair is None:
        return _with(base, note=why)
    sb, se = pair
    label = "%s → %s" % (sb.at.strftime("%Y-%m-%d %H:%M"), se.at.strftime("%Y-%m-%d %H:%M"))
    secs = (se.at - sb.at).total_seconds()
    try:
        bd = dbtime.breakdown(runner.run(TIME_SCRIPT, {"b": sb.id, "e": se.id}))
    except ValueError as exc:
        return _with(base, pair=(sb.id, se.id), label=label, note="昨天同一时段的时间模型取不全：%s" % exc)
    if bd.restarted:
        return _with(base, pair=(sb.id, se.id), label=label, note="昨天同一时段跨过一次实例重启，计数器清零，不可比")
    today_s = (te.at - tb.at).total_seconds() if tb.at and te.at else today.seconds
    return Baseline(today.label, today.breakdown, today_s, (sb.id, se.id), label, bd, secs)


def _with(base: Baseline, **kw) -> Baseline:
    return replace(base, **kw)


def _values(bd) -> dict:
    out = {"DB_TIME": bd.db_time_us}
    out.update({name: delta for name, delta, _ in bd.items})
    return out


def _ratio_text(today: float, yday: float) -> str:
    if yday <= 0:
        return "两边都为 0" if today <= 0 else "昨天为 0"
    r = today / yday
    if abs(r - 1) <= FLAT_BAND:
        return "基本持平（%.2f 倍）" % r
    return "%.2f 倍（%s %.0f%%）" % (r, "多" if r > 1 else "少", abs(r - 1) * 100)


def _rate_note(bl: Baseline) -> str:
    if bl.today_s and bl.seconds and abs(bl.today_s - bl.seconds) > FLAT_BAND * bl.seconds:
        return "（两段长度不同：本窗口 %.0f 分钟、昨天同一时段 %.0f 分钟，倍数按每分钟折算）" % (bl.today_s / 60, bl.seconds / 60)
    return ""


def _scaled(value: int, secs: Optional[float]) -> float:
    return value / secs if secs else float(value)


def render_block(bl: Optional[Baseline]) -> str:
    if bl is None:
        return ""
    out = ["## 与昨天同一时段对比（最近的窗口 %s）\n" % bl.today_label]
    if bl.today_bd is None or bl.today_bd.restarted or bl.today_bd.db_time_us <= 0:
        out.append("本窗口没有可比的 DB time（跨重启或为 0），不做对比。\n")
    elif bl.bd is None:
        out.append("取不到昨天同一时段的数：%s。没有昨天作参照时，不要把逐小时的上涨直接当成异常。\n" % bl.note)
    else:
        out.extend(_compare_lines(bl))
    out.append("> %s\n" % RAMP_NOTE)
    return "\n".join(out)


def _compare_lines(bl: Baseline) -> list:
    tv, yv = _values(bl.today_bd), _values(bl.bd)
    rows = []
    for name in _COMPARE:
        if name in tv and name in yv:
            ratio = _ratio_text(_scaled(tv[name], bl.today_s), _scaled(yv[name], bl.seconds))
            rows.append([name, "%.1f" % (tv[name] / 1e6), "%.1f" % (yv[name] / 1e6), ratio])
    head = _ratio_text(_scaled(tv["DB_TIME"], bl.today_s), _scaled(yv["DB_TIME"], bl.seconds))
    return ["昨天同一时段（本窗口往前 24 小时）：%s（快照 %d → %d）。本窗口的 DB_TIME 与之相比：%s%s。\n"
            % (bl.label, bl.pair[0], bl.pair[1], head, _rate_note(bl)),
            render.table(["Item", "本窗口（秒）", "昨天同一时段（秒）", "本窗口 / 昨天"], rows)]
