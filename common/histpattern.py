"""时段锁回溯里「采到次数 × 采样间隔」不是一次连续等待的三种形态(v1.6.2)。

阻塞对是按 (等待者, 阻塞者) 跨样本聚合出来的。下面三种情况里,把「采到 N 次 × 每样本 S 秒」当成「一次等了 N×S 秒」
会把短等待说成长阻塞,诱导去找根、结束会话或调大锁等待超时:

  · **轮流互等**:同一对会话两个方向都被采到(A 等 B、B 等 A),而且时间交错。是两边交替持锁、彼此短暂等待
    (例如同一个批处理被并发跑了两份,按批轮流拿同一批行),没有固定的根;两个方向各自的次数 × 间隔都不是连续等待。
    它也不是数据库会报错的死锁 —— 死锁会被检测出来并中止其中一方。
  · **反复重试**:等待方会话在时段内最后一次采到时,事务开始时刻晚于这对首次采到的时刻 —— 这对阻塞跨了等待方的
    好几次请求(典型是应用超时取消后马上重试,重新排到同一个阻塞者后面)。N×S 是阻塞持续的时长,
    不是哪一次请求等了这么久;最近一次请求最多等了「末次采到 − 事务开始 + 一个间隔」。
  · **断续出现**:采到次数 × 间隔明显短于首末次之间的跨度,中间有大段没采到 —— 是好几段等待,不是一次。

纯函数,不连库;输入是 histchain 的 Pair / Session。
"""
from __future__ import annotations

from datetime import datetime
from typing import Dict, FrozenSet, Iterable, Optional, Tuple

TS_FMT = "%Y-%m-%d %H:%M:%S"
# 采到次数 × 间隔不到首末次跨度(含一个间隔)的这个比例,算断续出现
INTERMITTENT_RATIO = 0.8


def _dt(s: str) -> Optional[datetime]:
    try:
        return datetime.strptime(s, TS_FMT)
    except (TypeError, ValueError):
        return None


def _overlap(a, b) -> bool:
    return a.first <= b.last and b.first <= a.last


def mutual_keys(pairs: Iterable) -> FrozenSet[FrozenSet[int]]:
    """两个方向都采到、且时间交错的会话对({A, B})。"""
    by_pair: Dict[Tuple[int, int], list] = {}
    for p in pairs:
        by_pair.setdefault((p.waiter, p.holder), []).append(p)
    out = set()
    for (w, h), ps in by_pair.items():
        if w == h or (h, w) not in by_pair:
            continue
        if any(_overlap(a, b) for a in ps for b in by_pair[(h, w)]):
            out.add(frozenset((w, h)))
    return frozenset(out)


def is_mutual(p, keys: FrozenSet[FrozenSet[int]]) -> bool:
    return frozenset((p.waiter, p.holder)) in keys


def span_s(p) -> Optional[float]:
    """首次到末次采到之间的秒数(同一个样本里只采到一次时是 0)。"""
    a, b = _dt(p.first), _dt(p.last)
    return (b - a).total_seconds() if a and b and b >= a else None


def retry_start(p, waiter_session) -> str:
    """等待方最后一次采到时的事务开始时刻晚于这对首次采到 → 这对阻塞跨了等待方的多次请求,返回该时刻;否则空串。"""
    xs = getattr(waiter_session, "xact_start", "") if waiter_session else ""
    if not xs or _dt(xs) is None or _dt(p.first) is None or _dt(p.last) is None:
        return ""
    return xs if p.first < xs <= p.last else ""


def last_request_s(p, step_s: Optional[float], waiter_session) -> Optional[float]:
    """反复重试时最近一次请求最多等了多久:末次采到 − 事务开始 + 一个间隔(不超过采到次数 × 间隔)。"""
    xs = retry_start(p, waiter_session)
    if not xs or step_s is None:
        return None
    bound = (_dt(p.last) - _dt(xs)).total_seconds() + step_s
    return min(bound, p.samples * step_s)


def intermittent(p, step_s: Optional[float]) -> bool:
    """采到次数 × 间隔明显短于首末次跨度:中间有大段没采到,是好几段等待。"""
    span = span_s(p)
    if step_s is None or span is None or p.samples <= 1:
        return False
    return p.samples * step_s < INTERMITTENT_RATIO * (span + step_s)


def mutual_groups(pairs: Iterable) -> Tuple[Tuple[int, int, int, int, str, str], ...]:
    """每组轮流互等一行:(A, B, A 等 B 采到次数, B 等 A 采到次数, 首次, 末次)。A < B,按总次数从多到少。"""
    pairs = tuple(pairs)
    keys = mutual_keys(pairs)
    out = []
    for key in keys:
        a, b = sorted(key)
        ab = [p for p in pairs if (p.waiter, p.holder) == (a, b)]
        ba = [p for p in pairs if (p.waiter, p.holder) == (b, a)]
        both = ab + ba
        out.append((a, b, sum(p.samples for p in ab), sum(p.samples for p in ba),
                    min(p.first for p in both), max(p.last for p in both)))
    return tuple(sorted(out, key=lambda g: (-(g[2] + g[3]), g[0], g[1])))


def same_statement(pairs: Iterable, a: int, b: int) -> str:
    """两个方向的等待语句是同一条(同一语句号,或同一段文本)时返回它的文本;否则空串。"""
    ab = [p for p in pairs if (p.waiter, p.holder) == (a, b)]
    ba = [p for p in pairs if (p.waiter, p.holder) == (b, a)]
    if not ab or not ba:
        return ""
    x, y = ab[0], ba[0]
    if x.sql_id and x.sql_id == y.sql_id:
        return x.query or x.sql_id
    return x.query if x.query and x.query == y.query else ""
