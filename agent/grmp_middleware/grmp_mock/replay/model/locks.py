"""锁表:从会话视图推出 pg_locks 的行,并按锁队列算出谁挡着谁。

- 每个在事务里的会话持有自己 virtualxid 上的 ExclusiveLock;有事务号的再持有自己 transactionid 上的 ExclusiveLock。
- 普通业务的活跃会话按 SQL 种类持有涉及表的 AccessShareLock(查询)或 RowExclusiveLock(增删改)。
- 等待者被谁挡:同一把锁上排在它前面、模式冲突的等待者(队列),否则是模式冲突的持有者。
  这与 pg_thread_wait_status.block_sessionid 的口径一致:排在 ALTER 后面的查询记在 ALTER 名下。
- pg_blocking_pids 口径(blockers_all):全部冲突的持有者 + 排在前面的冲突等待者。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .session_types import LockReq, SessionView

MODES = ("AccessShareLock", "RowShareLock", "RowExclusiveLock", "ShareUpdateExclusiveLock", "ShareLock",
         "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock")
_CONFLICTS = {
    "AccessShareLock": {"AccessExclusiveLock"},
    "RowShareLock": {"ExclusiveLock", "AccessExclusiveLock"},
    "RowExclusiveLock": {"ShareLock", "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock"},
    "ShareUpdateExclusiveLock": {"ShareUpdateExclusiveLock", "ShareLock", "ShareRowExclusiveLock", "ExclusiveLock",
                                 "AccessExclusiveLock"},
    "ShareLock": {"RowExclusiveLock", "ShareUpdateExclusiveLock", "ShareRowExclusiveLock", "ExclusiveLock",
                  "AccessExclusiveLock"},
    "ShareRowExclusiveLock": {"RowExclusiveLock", "ShareUpdateExclusiveLock", "ShareLock", "ShareRowExclusiveLock",
                              "ExclusiveLock", "AccessExclusiveLock"},
    "ExclusiveLock": {"RowShareLock", "RowExclusiveLock", "ShareUpdateExclusiveLock", "ShareLock",
                      "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock"},
    "AccessExclusiveLock": set(MODES),
}
_DML = {"insert": "RowExclusiveLock", "update": "RowExclusiveLock", "delete": "RowExclusiveLock"}


def conflicts(a: str, b: str) -> bool:
    return b in _CONFLICTS.get(a, set())


@dataclass(frozen=True)
class LockRow:
    session: SessionView
    lock: LockReq
    granted: bool

    @property
    def pid(self) -> int:
        return self.session.pid


def implicit_locks(view: SessionView, sql_kind: str, tables: Sequence[str]) -> Tuple[LockReq, ...]:
    """普通业务活跃会话按 SQL 种类持有的表锁。"""
    if not view.active or view.waiting_lock or view.kind not in ("pool", "crowd", "job"):
        return ()
    mode = _DML.get(sql_kind, "AccessShareLock")
    return tuple(LockReq("relation", mode, relation=t, since=view.query_start or 0.0) for t in tables)


def rows_for(views: Sequence[SessionView], kinds: Mapping[int, Tuple[str, Tuple[str, ...]]]) -> List[LockRow]:
    """全部锁行。kinds:sql id → (种类, 涉及的表)。"""
    out: List[LockRow] = []
    for v in views:
        if v.xact_start is not None or v.active:
            out.append(LockRow(v, LockReq("virtualxid", "ExclusiveLock", xid_of=v.key, since=v.xact_start or 0.0), True))
        held = list(v.held)
        kind, tables = kinds.get(v.sql_id, ("select", ()))
        held.extend(implicit_locks(v, kind, tables))
        out.extend(LockRow(v, h, True) for h in held)
        if v.lock_wait is not None:
            out.append(LockRow(v, v.lock_wait, False))
    return out


def _qkey(r: LockRow) -> Tuple[float, int]:
    return (r.lock.since, r.pid)


class LockGraph:
    """一个时刻的锁表。谁挡谁按需算一次、整张图共用:每把锁的等待队列只排一次序,顺序扫一遍,
    记住「到目前为止每种模式最后一个等待者」,每个等待者 O(模式数) 定出 block_sessionid。"""

    def __init__(self, rows: Sequence[LockRow]):
        self._rows = tuple(rows)
        self._by_target: Dict[Tuple[str, str, str], List[LockRow]] = {}
        for r in self._rows:
            self._by_target.setdefault(r.lock.target(), []).append(r)
        self._waiting = tuple(r for r in self._rows if not r.granted)
        self._blk: Optional[Dict[int, Tuple[LockRow, Optional[LockRow]]]] = None
        self._first_wait: Optional[Dict[str, LockRow]] = None

    @property
    def rows(self) -> Tuple[LockRow, ...]:
        return self._rows

    def waiting(self) -> List[LockRow]:
        return list(self._waiting)

    def holders(self, target) -> List[LockRow]:
        return [r for r in self._by_target.get(target, []) if r.granted]

    def queue(self, target) -> List[LockRow]:
        return sorted((r for r in self._by_target.get(target, []) if not r.granted), key=_qkey)

    def blocker(self, row: LockRow) -> Optional[LockRow]:
        """block_sessionid 口径:排在前面的冲突等待者优先(离自己最近的那个),否则第一个冲突持有者。"""
        hit = self._blockers().get(id(row))
        if hit is not None and hit[0] is row:
            return hit[1]
        return self._blocker_slow(row)                   # 不是本图里的行(调用方自己拼的):逐个算

    def _blocker_slow(self, row: LockRow) -> Optional[LockRow]:
        target = row.lock.target()
        ahead = [w for w in self.queue(target) if _qkey(w) < _qkey(row)]
        for w in reversed(ahead):
            if conflicts(row.lock.mode, w.lock.mode):
                return w
        return self._holder_blocker(row, sorted(self.holders(target), key=lambda r: r.lock.since))

    @staticmethod
    def _holder_blocker(row: LockRow, holders: Sequence[LockRow]) -> Optional[LockRow]:
        for h in holders:
            if h.session.key != row.session.key and conflicts(row.lock.mode, h.lock.mode):
                return h
        return None

    def _blockers(self) -> Dict[int, Tuple[LockRow, Optional[LockRow]]]:
        if self._blk is None:
            out: Dict[int, Tuple[LockRow, Optional[LockRow]]] = {}
            for rows in self._by_target.values():
                waiters = sorted((r for r in rows if not r.granted), key=_qkey)
                if waiters:
                    holders = sorted((r for r in rows if r.granted), key=lambda r: r.lock.since)
                    self._scan_queue(waiters, holders, out)
            self._blk = out
        return self._blk

    def _scan_queue(self, waiters: Sequence[LockRow], holders: Sequence[LockRow],
                    out: Dict[int, Tuple[LockRow, Optional[LockRow]]]) -> None:
        last: Dict[str, Tuple[int, LockRow]] = {}          # 模式 → (队列位置, 该模式最后一个等待者)
        i = 0
        while i < len(waiters):
            j = i
            while j < len(waiters) and _qkey(waiters[j]) == _qkey(waiters[i]):
                j += 1                                     # 排队键相同的一组互不算「排在前面」
            for row in waiters[i:j]:
                ahead = [pw for m, pw in last.items() if conflicts(row.lock.mode, m)]
                blk = max(ahead, key=lambda pw: pw[0])[1] if ahead else self._holder_blocker(row, holders)
                out[id(row)] = (row, blk)
            for k in range(i, j):
                last[waiters[k].lock.mode] = (k, waiters[k])
            i = j

    def blockers_all(self, row: LockRow) -> List[LockRow]:
        """pg_blocking_pids 口径。"""
        target = row.lock.target()
        out = [h for h in self.holders(target) if h.session.key != row.session.key and conflicts(row.lock.mode, h.lock.mode)]
        ahead = [w for w in self.queue(target) if (w.lock.since, w.pid) < (row.lock.since, row.pid)]
        out.extend(w for w in ahead if conflicts(row.lock.mode, w.lock.mode))
        return out

    def same_lock_holders(self, row: LockRow) -> List[LockRow]:
        """同一把锁上已授予的持有者,不判冲突(lockwait.pairs 的原始口径)。"""
        return [h for h in self.holders(row.lock.target()) if h.session.key != row.session.key]

    def root_of(self, row: LockRow, limit: int = 32) -> Optional[LockRow]:
        """顺着 blocker 往上找到自己不在等锁的那个持有者。"""
        cur, seen = row, set()
        for _ in range(limit):
            b = self.blocker(cur)
            if b is None:
                return None if cur is row else cur
            if b.session.key in seen:
                return b
            seen.add(b.session.key)
            nxt = self._first_waiting(b.session.key)
            if nxt is None:
                return b
            cur = nxt
        return cur

    def _first_waiting(self, session_key: str) -> Optional[LockRow]:
        if self._first_wait is None:
            first: Dict[str, LockRow] = {}
            for w in self._waiting:
                first.setdefault(w.session.key, w)
            self._first_wait = first
        return self._first_wait.get(session_key)

    def blocked_count(self, session_key: str) -> int:
        """block_sessionid 指向这个会话的等待者个数。"""
        return sum(1 for w in self._waiting if (b := self.blocker(w)) is not None and b.session.key == session_key)
