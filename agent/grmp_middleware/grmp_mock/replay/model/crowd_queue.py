"""人群排在同一行上(crowds[].wait 写 tuple 锁 + behind):PostgreSQL 9.2 系的行锁排队(待核实)。

  wait: {lock: {tuple: acct.t_account, row: "(41873,7)"}, behind: {xid_of: "explicit:H"}}

一行被持有方(behind 指向的事务)改过、还没提交时:第一个来改这一行的会话先拿到这一行的 tuple 锁(ExclusiveLock),
再等持有方的事务号(ShareLock);后来的都排在这一行的 tuple 锁上,等那个队首。
队首 = 此刻在场成员里「这次请求」开始最早的那个(同时开始的按成员序号);配合 cycle,队首到点被应用取消后,
下一个最早的顶上。block_sessionid 口径下就成了一条链:后来者 → 前一个排队者 → … → 队首 → 持有方。

等待汇总:队首那一份记在 transactionid 上,其余记在 tuple 上。
"""
from __future__ import annotations

import bisect
from dataclasses import replace
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from ..series import Curve
from ..world import WorldError
from .session_types import SessionView, lock_req, wait_for_event

KEY = "behind"


def enabled(wait: Mapping[str, Any]) -> bool:
    return wait.get(KEY) is not None


def validate(crowd_id: str, wait: Mapping[str, Any]) -> None:
    """世界文件的写法检查:behind 只能配 tuple 锁,且要写成 {xid_of: 会话 key}。"""
    if not enabled(wait):
        return
    lock = wait.get("lock")
    if not (isinstance(lock, Mapping) and "tuple" in lock):
        raise WorldError("人群 %s 的 wait.behind 只能和 tuple 锁一起写(队首持这一行的 tuple 锁、等 behind):%r"
                         % (crowd_id, dict(wait)))
    behind = wait[KEY]
    if not (isinstance(behind, Mapping) and "xid_of" in behind):
        raise WorldError("人群 %s 的 wait.behind 要写成 {xid_of: \"explicit:会话\"}:%r" % (crowd_id, behind))


def head_index(views: Sequence[SessionView]) -> Optional[int]:
    """在场成员里这次请求开始最早的那个(同时开始的按成员先后)。"""
    if not views:
        return None
    return min(range(len(views)), key=lambda k: (views[k].query_start or 0.0, k))


def apply(wait: Mapping[str, Any], views: Sequence[SessionView]) -> List[SessionView]:
    """把队首换成「持这一行的 tuple 锁、等 behind」;其余照旧等 tuple 锁。返回新列表,不改入参。"""
    out = list(views)
    i = head_index(out) if enabled(wait) else None
    if i is None or out[i].lock_wait is None:
        return out
    head = out[i]
    row = head.lock_wait
    behind = lock_req(dict(wait[KEY]), "ShareLock", head.query_start or row.since)
    out[i] = replace(head, lock_wait=behind, held=tuple(head.held) + (row,), wait=wait_for_event(behind.locktype))
    return out


def _piece(v0: float, v1: float, width: float, cap: float) -> float:
    """线性段上 min(cap, v) 的积分。"""
    if width <= 0:
        return 0.0
    if v0 >= cap and v1 >= cap:
        return cap * width
    if v0 <= cap and v1 <= cap:
        return (v0 + v1) * width / 2.0
    x = width * (cap - v0) / (v1 - v0)                 # 穿过 cap 的位置
    lo, hi = (x, width - x) if v0 < cap else (width - x, x)
    below = (min(v0, v1) + cap) * lo / 2.0
    return below + cap * hi


def capped_integral(curve: Curve, cap: float, t0: float, t1: float) -> float:
    """∫ min(cap, curve) dt,t0 到 t1。"""
    if t1 <= t0:
        return 0.0
    marks = [t0] + [x for x in curve.breakpoints() if t0 < x < t1] + [t1]
    total = 0.0
    for a, b in zip(marks, marks[1:]):
        if curve.step:
            total += min(cap, curve.value(a)) * (b - a)
        else:
            total += _piece(curve.value(a), _right_value(curve, b), b - a, cap)
    return total


def _right_value(curve: Curve, t: float) -> float:
    """段右端的取值:跳变点取跳变前的值(线性曲线同一时刻两个点时)。"""
    ts = curve.breakpoints()
    i = bisect.bisect_left(ts, t)
    if i < len(ts) and ts[i] == t:
        return curve.points[i][1]
    return curve.value(t)


def split_seconds(curve: Curve, origin: float, t: float) -> Tuple[float, float]:
    """人群秒数拆成 (队首的秒数, 排在 tuple 上的秒数)。"""
    total = curve.integral(origin, t) if t > origin else 0.0
    head = capped_integral(curve, 1.0, origin, t)
    return head, max(0.0, total - head)
