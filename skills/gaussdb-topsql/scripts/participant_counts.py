"""核对同一 SQL 两端累计计数的来源。快照、实时采样和磁盘基线使用同一格式。"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import json
from typing import NamedTuple, Optional


class Participant(NamedTuple):
    node: str
    user: str
    calls: Optional[int]
    elapsed_us: Optional[int]
    rows: Optional[int]
    cpu_us: Optional[int]
    io_us: Optional[int]


class Change(NamedTuple):
    calls: int
    elapsed_us: int
    rows: Optional[int]
    self_us: Optional[int]          # CPU + 数据 IO
    cpu_us: Optional[int] = None    # 只算 CPU(问「谁最吃 CPU」按它排,不能用 self_us —— 那里含数据 IO)


class Comparison(NamedTuple):
    status: str
    paired: int
    change: Optional[Change]


def decode(raw):
    """旧白名单、坏数据或重复的节点/用户都不能证明完整的来源集合。"""
    try:
        values = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(values, (list, tuple)) or not values:
            return None
        members = {}
        for value in values:
            node, user, *counts = value
            if not isinstance(node, str) or not node or not isinstance(user, str) or not user:
                return None
            if (node, user) in members or len(counts) != 5:
                return None
            members[node, user] = Participant(node, user, *(int(v) if v is not None else None for v in counts))
        return tuple(members[key] for key in sorted(members))
    except (ValueError, TypeError, OverflowError):
        return None


def _subtract(b, a):
    if None in (b.calls, a.calls, b.elapsed_us, a.elapsed_us):
        return "missing_counters", None
    calls, elapsed = a.calls - b.calls, a.elapsed_us - b.elapsed_us
    rows = a.rows - b.rows if a.rows is not None and b.rows is not None else None
    if calls < 0 or elapsed < 0 or (rows is not None and rows < 0):
        return "counter_decreased", None
    if not calls and elapsed:
        return "missing_counters", None
    cpu_us = a.cpu_us - b.cpu_us if None not in (b.cpu_us, a.cpu_us) and a.cpu_us >= b.cpu_us else None
    io_us = a.io_us - b.io_us if None not in (b.io_us, a.io_us) and a.io_us >= b.io_us else None
    self_us = cpu_us + io_us if cpu_us is not None and io_us is not None else None
    return "measured", Change(calls, elapsed, rows, self_us, cpu_us)


def _sum_optional(values):
    return None if any(v is None for v in values) else sum(values)


def compare(before, after) -> Comparison:
    if not before or not after:
        return Comparison("participant_scope_unknown", 0, None)
    left = {(m.node, m.user): m for m in before}
    right = {(m.node, m.user): m for m in after}
    status = "measured" if left.keys() == right.keys() else "participants_changed"
    matched = []
    for key in left.keys() & right.keys():
        reason, change = _subtract(left[key], right[key])
        if change is not None:
            matched.append(change)
        elif status == "measured" or (status == "missing_counters" and reason == "counter_decreased"):
            status = reason
    if not matched:
        return Comparison(status, 0, None)
    combined = Change(sum(c.calls for c in matched), sum(c.elapsed_us for c in matched),
                      _sum_optional([c.rows for c in matched]), _sum_optional([c.self_us for c in matched]),
                      _sum_optional([c.cpu_us for c in matched]))
    return Comparison(status, len(matched), combined)


def zero_like(members):
    """起点取数没截断、却查不到这条语句时的起点:同一组节点 / 执行用户,各计数为零(缺测的列仍缺测)。

    取数脚本只返回调用次数 > 0 的语句(HAVING / WHERE calls > 0),而起点返回的行数不到取数宽度 = 没截断,
    所以起点里没有它 = 那一刻它的累计调用为零。"""
    if not members:
        return None
    return tuple(Participant(m.node, m.user, *(0 if v is not None else None for v in m[2:])) for m in members)
