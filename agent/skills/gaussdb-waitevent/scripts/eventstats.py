"""等待事件的单次平均与相邻窗口对照 —— 纯函数,不连库(1.6.2)。

**为什么要有。** 等待事件表原来只有次数和总耗时。「读写次数持平、单次 IO 变慢」是存储侧变慢的典型特征
(同样多的读写,每次更慢),和「业务量上涨、读写次数跟着涨」的处置方向完全不同;只看总耗时两者都是「涨了」,
要读的人自己拿两列相除、再跨窗口比,才分得清。

**做法。** waitevent.events 每行有窗口内的等待次数(waits)和总耗时(wait_us),相除就是单次平均(µs);
次数为 0 时没有单次平均,写「—」。多窗口时,对本窗口耗时靠前的 COMPARE_TOP 个事件,再加上其余有等待的
IO 类事件(不论排第几,最多 IO_EXTRA_MAX 个;日志写、数据文件写这类单次变慢正是存储侧的信号,常排不进前几),
各写一行和紧挨在前的窗口对照:次数 a→b(变化在 COUNT_FLAT_BAND 以内算持平)、单次 c→d(倍数)。IO 类事件次数持平而单次变慢到
SLOW_FACTOR 倍以上时,另加一句存储侧特征的提示。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from dataclasses import dataclass
from typing import Optional

from common.grmp.values import as_int

# 门槛。改门槛只改这里。
COMPARE_TOP = 3           # 每个窗口对照耗时靠前的几个事件
IO_EXTRA_MAX = 10         # 靠前几个之外,另列有等待的 IO 类事件最多几个(按耗时)
COUNT_FLAT_BAND = 0.10    # 次数变化在 ±10% 以内算持平
SLOW_FACTOR = 1.5         # 单次平均变慢到 1.5 倍以上
IO_CLASS = "IO_EVENT"

STORAGE_NOTE = ("IO 类事件次数持平、单次平均明显变慢：同样多的读写，每次更慢 —— 更像存储侧（磁盘、存储网络、"
                "同一存储上的其他负载）变慢，不是业务量上涨；先查同一时段存储的延迟与繁忙度，再看是不是某几条 SQL 的读写方式变了。")


@dataclass(frozen=True)
class EventDelta:
    wait_class: str
    event: str
    waits_prev: Optional[int]       # 前一窗口没有这个事件时 None
    waits_cur: int
    avg_prev: Optional[float]       # 次数为 0 或前一窗口没有时 None
    avg_cur: Optional[float]


def avg_us(row) -> Optional[float]:
    waits = as_int(row.get("waits"))
    return as_int(row.get("wait_us")) / waits if waits > 0 else None


def avg_text(value: Optional[float]) -> str:
    return "—" if value is None else "%.1f" % value


def _key(row) -> tuple:
    return (str(row.get("wait_class") or ""), str(row.get("event") or ""))


def _is_io(row) -> bool:
    return str(row.get("wait_class") or "").upper() == IO_CLASS


def _active(row) -> bool:
    return as_int(row.get("waits")) > 0 or as_int(row.get("wait_us")) > 0


def pick(cur_events, top: int = COMPARE_TOP) -> tuple:
    """(耗时靠前的 top 个, 其余有等待的 IO 类事件)。后者不论排第几都列,最多 IO_EXTRA_MAX 个。"""
    ranked = sorted(cur_events or (), key=lambda r: -as_int(r.get("wait_us")))
    head = tuple(ranked[:int(top)])
    extra = tuple([r for r in ranked[int(top):] if _is_io(r) and _active(r)][:IO_EXTRA_MAX])
    return head, extra


def _delta(prev: dict, row) -> EventDelta:
    old = prev.get(_key(row))
    return EventDelta(_key(row)[0], _key(row)[1],
                      as_int(old.get("waits")) if old else None, as_int(row.get("waits")),
                      avg_us(old) if old else None, avg_us(row))


def compare(prev_events, cur_events, top: int = COMPARE_TOP) -> tuple:
    """本窗口耗时靠前的 top 个事件和其余 IO 类事件,逐个和前一窗口的同名事件对照。"""
    prev = {_key(r): r for r in prev_events or ()}
    head, extra = pick(cur_events, top)
    return tuple(_delta(prev, row) for row in head + extra)


def count_flat(d: EventDelta) -> bool:
    if d.waits_prev is None or d.waits_prev <= 0:
        return False
    return abs(d.waits_cur - d.waits_prev) / d.waits_prev <= COUNT_FLAT_BAND


def slow_factor(d: EventDelta) -> Optional[float]:
    if d.avg_prev is None or d.avg_cur is None or d.avg_prev <= 0:
        return None
    return d.avg_cur / d.avg_prev


def storage_like(d: EventDelta) -> bool:
    factor = slow_factor(d)
    return d.wait_class.upper() == IO_CLASS and count_flat(d) and factor is not None and factor >= SLOW_FACTOR


def _count_text(d: EventDelta) -> str:
    if d.waits_prev is None:
        return "前一窗口没有这个事件"
    if d.waits_prev <= 0:
        return "前一窗口为 0"
    if count_flat(d):
        return "持平"
    return "变化 %+.0f%%" % ((d.waits_cur - d.waits_prev) * 100.0 / d.waits_prev)


def line(d: EventDelta) -> str:
    factor = slow_factor(d)
    prev_waits = "—" if d.waits_prev is None else str(d.waits_prev)
    return ("- 事件 %s：次数 %s→%d（%s），单次 %s→%s µs（%s）"
            % (d.event, prev_waits, d.waits_cur, _count_text(d), avg_text(d.avg_prev), avg_text(d.avg_cur),
               "×%.2f" % factor if factor is not None else "无法比较"))


def render_block(prev_events, cur_events) -> str:
    """前一窗口不可用(None)或本窗口没有事件时返回空串。"""
    if prev_events is None or not cur_events:
        return ""
    deltas = compare(prev_events, cur_events)
    _, extra = pick(cur_events)
    scope = "本窗口耗时靠前的 %d 个等待事件" % (len(deltas) - len(extra))
    if extra:
        scope += "，另加其余 IO 类事件 %d 个" % len(extra)
    out = ["### 与前一窗口对照（%s）\n" % scope]
    out.extend(line(d) for d in deltas)
    if any(storage_like(d) for d in deltas):
        out.extend(["", "> %s" % STORAGE_NOTE])
    return "\n".join(out) + "\n"
