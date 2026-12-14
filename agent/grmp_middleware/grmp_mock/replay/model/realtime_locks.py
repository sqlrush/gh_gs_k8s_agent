"""实时类(realtime 家族)的锁细节:openGauss 口径的 locktag / locktag_decode、pg_locks 的完整行、
pg_thread_wait_status 的每线程一行。只组合核心接口(LockGraph、SessionView、目录),不改核心。

- locktag:编码直接调核心 projectors/_util.locktag(openGauss 的 LockTagType 编号,全库一种写法);
  这里只做 locktag_decode(),从标签各段解出,与标签一定一致。object 之后的编号(待核实)。
- pg_locks 的完整行 = LockGraph 的行,再补上「表锁带出来的索引锁」:规划器打开查询涉及表的全部索引,
  查询类(AccessShare / RowShare)给索引上 AccessShareLock,增删改(RowExclusive)给 RowExclusiveLock,
  持有到事务结束。这样 LCK-2 的 C 是 5 把锁(表 + 两个索引 + 事务号 + 虚拟事务号)、LCK-4 的持有方是 6 把,
  与剧本一致。世界里已显式写了的索引锁不重复补。
- 采集会话自己(GRMP 这次查询)在 pg_locks 里也有几行:系统视图与系统表上的 AccessShareLock(只给 perf.locks 用)。
- pg_thread_wait_status:每个会话一行;等锁的 wait_status 为 acquire lock、wait_event 为锁类型、lockmode 为请求的模式,
  block_sessionid 按 LockGraph.blocker(排在前面的冲突等待者优先,否则冲突的持有者)。
"""
from __future__ import annotations

import weakref
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence

from ..projectors import _util
from .locks import LockGraph, LockRow
from .session_types import LockReq, SessionView

LOCKTAG_TYPE = {"relation": 0, "extend": 1, "partition": 2, "partition_seq": 3, "page": 4, "tuple": 5,
                "transactionid": 6, "virtualxid": 7, "object": 8, "userlock": 9, "advisory": 10}
LOCK_TYPES = frozenset(LOCKTAG_TYPE)
_INDEX_MODE = {"AccessShareLock": "AccessShareLock", "RowShareLock": "AccessShareLock",
               "RowExclusiveLock": "RowExclusiveLock"}
# 采集会话自己查询时持有的系统对象锁(perf.locks 关联 pg_class / pg_stat_activity,视图定义里还连 pg_database、pg_authid)(待核实)
SELF_CATALOG_LOCKS = ("pg_locks", "pg_class", "pg_stat_activity", "pg_database", "pg_authid")
WRITE_FREE_MODES = frozenset({"AccessShareLock", "RowShareLock"})

_CACHE: "weakref.WeakKeyDictionary[Any, Dict[str, Any]]" = weakref.WeakKeyDictionary()


def memo(st, name: str, fn: Callable[[], Any]) -> Any:
    """一次调用(同一个 State)内按名字缓存,不改 State 本身。"""
    box = _CACHE.setdefault(st, {})
    if name not in box:
        box[name] = fn()
    return box[name]


# -- 对象标识 -------------------------------------------------------------------

@dataclass(frozen=True)
class RelIdent:
    db: str
    db_oid: int
    oid: int
    schema: str
    name: str
    is_index: bool

    @property
    def qualified(self) -> str:
        return "%s.%s" % (self.schema, self.name)


def _db_oid(st, name: str) -> int:
    db = st.model.catalog.database(name)
    return db.oid if db else 0


def rel_ident(st, name: str) -> Optional[RelIdent]:
    """锁里写的对象名 → 表或索引的标识(schema.名 或 裸名都认)。认不出返回 None。"""
    if not name:
        return None
    cat = st.model.catalog
    tbl = cat.table(name)
    if tbl is not None:
        return RelIdent(tbl.db, _db_oid(st, tbl.db), tbl.oid, tbl.schema, tbl.name, False)
    ix = cat.index(name.split(".")[-1])
    if ix is None:
        return None
    owner = cat.table("%s.%s" % (ix.schema, ix.table))
    db = owner.db if owner else cat.default_db
    return RelIdent(db, _db_oid(st, db), ix.oid, ix.schema, ix.name, True)


def lock_object(st, lock: LockReq, db: Optional[str] = None) -> str:
    """pg_locks.relation 关联本库 pg_class 得到的 schema.名;不是本库的对象或不是表锁给空串。"""
    if lock.locktype not in ("relation", "tuple", "page", "extend"):
        return ""
    ident = rel_ident(st, lock.relation)
    return ident.qualified if ident is not None and ident.db == (db or st.db) else ""


def relname(st, lock: LockReq, db: Optional[str] = None) -> str:
    """perf.locks 的 relname:本库对象给表名(不带 schema),系统视图 / 表给原名,其余给空串。"""
    if lock.relation in SELF_CATALOG_LOCKS:
        return lock.relation
    q = lock_object(st, lock, db)
    return q.split(".", 1)[1] if q else ""


# -- 锁标签:编码全库只有一种写法(projectors/_util.locktag),这里只做 locktag_decode() -----------------

def locktag(st, lock: LockReq, view: SessionView) -> str:
    """pg_locks.locktag。直接用核心的 _util.locktag(openGauss 的类型号),各家族同一把锁写法一致。"""
    return _util.locktag(st, lock, view.db)


def _fields(tag: str) -> List[int]:
    try:
        return [int(x, 16) for x in tag.split(":")]
    except ValueError:
        return []


def locktag_decode(st, lock: LockReq, view: SessionView) -> str:
    """locktag_decode() 的文字,从锁标签各段解出来(与 locktag 一定对得上)。
    transactionid 与 tuple 的写法照基线录像;relation 与 virtualxid(待核实)。"""
    f = _fields(locktag(st, lock, view))
    if len(f) != 6:
        return ""
    code = f[5]
    if code == LOCKTAG_TYPE["transactionid"]:
        return "locktype:transactionid, transactionid:%d" % (f[0] | (f[1] << 32))
    if code == LOCKTAG_TYPE["tuple"]:
        return "locktype:tuple, database:%d, relation:%d, page:=%d, tuple:%d, bucket:0" % (f[0], f[1], f[2], f[3])
    if code in (LOCKTAG_TYPE["relation"], LOCKTAG_TYPE["extend"]):
        return "locktype:%s, database:%d, relation:%d, bucket:0" % (lock.locktype, f[0], f[1])
    if code == LOCKTAG_TYPE["virtualxid"]:
        return "locktype:virtualxid, virtualxid:%d/%d" % (f[0], f[1])
    return "locktype:%s" % lock.locktype


# -- pg_locks 的完整行 ------------------------------------------------------------

def _index_locks(st, row: LockRow, t: float) -> List[LockRow]:
    mode = _INDEX_MODE.get(row.lock.mode)
    tbl = st.model.catalog.table(row.lock.relation) if mode and row.lock.locktype == "relation" else None
    if tbl is None:
        return []
    return [LockRow(row.session, LockReq("relation", mode, relation="%s.%s" % (ix.schema, ix.name), since=row.lock.since),
                    True) for ix in tbl.live_indexes(t)]


def expand_rows(st, rows: Sequence[LockRow], t: float) -> List[LockRow]:
    """LockGraph 的行 + 表锁带出来的索引锁(去重:同一会话同一对象同一模式只留一行)。"""
    out: List[LockRow] = []
    seen = set()
    for r in rows:
        extra = _index_locks(st, r, t) if r.granted else []
        for x in [r] + extra:
            key = (x.session.key, x.lock.target(), x.lock.mode, x.granted)
            if key not in seen:
                seen.add(key)
                out.append(x)
    return out


def pg_locks(st) -> List[LockRow]:
    """此刻 pg_locks 的全部行(含索引锁),一次调用内缓存。"""
    return memo(st, "pg_locks", lambda: expand_rows(st, st.locks.rows, st.t))


def self_catalog_rows(st) -> List[LockRow]:
    """采集会话自己在系统对象上的 AccessShareLock(perf.locks 这类查 pg_locks 的语句会看到自己)。"""
    me = st.self_view
    return [LockRow(me, LockReq("relation", "AccessShareLock", relation=n, since=st.t - 0.002), True)
            for n in SELF_CATALOG_LOCKS]


def held_by(st, view: SessionView) -> List[LockRow]:
    return [r for r in pg_locks(st) if r.granted and r.session.key == view.key]


def write_lock_count(rows: Sequence[LockRow]) -> int:
    """diag.xact_rollback_risk 的口径:AccessShare / RowShare 以外都算写锁(含虚拟事务号上的 ExclusiveLock)。"""
    return sum(1 for r in rows if r.lock.mode not in WRITE_FREE_MODES)


# -- pg_thread_wait_status ----------------------------------------------------------

@dataclass(frozen=True)
class WaitRow:
    view: SessionView
    status: str
    event: str
    lockmode: str
    lock: Optional[LockReq]
    blocker: Optional[SessionView]

    @property
    def block_sessionid(self) -> Optional[int]:
        b = self.blocker
        return b.sessionid if b is not None and b.sessionid != self.view.sessionid else None


def wait_rows_for(views: Sequence[SessionView], graph: LockGraph) -> List[WaitRow]:
    waiting = {w.session.key: w for w in graph.waiting()}
    out = []
    for v in views:
        w = waiting.get(v.key)
        if w is None:
            out.append(WaitRow(v, v.wait.status, v.wait.event, "", None, None))
            continue
        b = graph.blocker(w)
        out.append(WaitRow(v, "acquire lock", w.lock.locktype, w.lock.mode, w.lock, b.session if b else None))
    return out


def wait_rows(st) -> List[WaitRow]:
    """此刻每个会话一行(含采集会话自己),一次调用内缓存。"""
    return memo(st, "wait_rows", lambda: wait_rows_for(st.sessions, st.locks))


def wait_row_of(st, view: SessionView) -> Optional[WaitRow]:
    return next((w for w in wait_rows(st) if w.view.key == view.key), None)


def blocked_count(st, view: SessionView) -> int:
    """block_sessionid 指向这个会话的线程数(diag.xact_rollback_risk 的 direct_waiters)。"""
    return sum(1 for w in wait_rows(st) if w.blocker is not None and w.blocker.key == view.key)
