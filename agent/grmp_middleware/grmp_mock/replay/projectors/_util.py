"""投影器共用的小工具:参数取值、OID、锁标签、pg_stat_activity 一行的标准写法。"""
from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, Mapping, Optional, Tuple

from ..model.locks import LockRow
from ..model.session_types import LockReq, SessionView

# openGauss 锁类型编号(locktag 的最后一段)
# openGauss 的 LockTagType 编号(比 PG 多 partition、partition_seq 两项;基线录像里 transactionid=6、tuple=5)。
# 8 以后各项待核实。
_LOCKTYPE_ID = {"relation": 0, "extend": 1, "partition": 2, "partition_seq": 3, "page": 4, "tuple": 5,
                "transactionid": 6, "virtualxid": 7, "object": 8, "userlock": 9, "advisory": 10}


def p_int(params: Mapping[str, str], key: str, default: int) -> int:
    try:
        return int(str(params.get(key, default)).strip())
    except (TypeError, ValueError):
        return default


def p_float(params: Mapping[str, str], key: str, default: float) -> float:
    try:
        return float(str(params.get(key, default)).strip())
    except (TypeError, ValueError):
        return default


def p_str(params: Mapping[str, str], key: str, default: str = "") -> str:
    val = params.get(key)
    return default if val is None else str(val).strip().strip("'")


def p_time(st, params: Mapping[str, str], key: str) -> Optional[float]:
    """窗口参数(本地时间串)→ 场景时刻;认不出返回 None。"""
    raw = p_str(params, key)
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return st.scene_of(_dt.datetime.strptime(raw[:26], fmt))
        except ValueError:
            continue
    return None


def db_oid(st, name: str) -> int:
    db = st.model.catalog.database(name)
    return db.oid if db else 0


def rel_oid(st, qualified: str) -> int:
    t = st.model.catalog.table(qualified) if qualified else None
    return t.oid if t else 0


def xid_of(st, session_key: str) -> int:
    """会话的事务号:明确会话写了 xid 用它,否则按会话 key 给一个确定的号(只用于锁标签,不参与计算)。"""
    for v in st.sessions:
        if v.key == session_key and v.xid:
            return int(v.xid)
    from .. import noise
    return 9_870_000_000 + int(noise.unit("xid", session_key) * 9_000_000)


def vxid_of(view: SessionView) -> str:
    from .. import noise
    backend = 1 + int(noise.unit("bid", view.key) * 1500)
    return "%d/%d" % (backend, 1 + int(noise.unit("lxid", view.key, view.xact_start or 0) * 9_000_000))


def locktag(st, lock: LockReq, view_db: str) -> str:
    """openGauss pg_locks.locktag 的写法:各字段十六进制,冒号分隔,最后一段是锁类型编号。"""
    lt = _LOCKTYPE_ID.get(lock.locktype, 0)
    if lock.locktype == "relation":
        return "%x:%x:0:0:0:%x" % (db_oid(st, view_db), rel_oid(st, lock.relation), lt)
    if lock.locktype == "transactionid":
        xid = xid_of(st, lock.xid_of)
        return "%x:%x:0:0:0:%x" % (xid & 0xFFFFFFFF, xid >> 32, lt)
    if lock.locktype == "virtualxid":
        view = next((v for v in st.sessions if v.key == lock.xid_of), None)
        backend, lxid = (vxid_of(view).split("/") if view else ("1", "1"))
        return "%x:%x:0:0:0:%x" % (int(backend), int(lxid), lt)
    if lock.locktype == "tuple":
        page, off = _row_id(lock.xid_of)
        return "%x:%x:%x:%x:0:%x" % (db_oid(st, view_db), rel_oid(st, lock.relation), page, off, lt)
    return "0:0:0:0:0:%x" % lt


def _row_id(text: str) -> Tuple[int, int]:
    """行标识 "(页,偏移)" → (页, 偏移);写错按 (0, 1)。"""
    try:
        page, off = str(text).strip("() ").split(",")
        return int(page), int(off)
    except ValueError:
        return 0, 1


def ago(st, t: Optional[float]) -> Optional[float]:
    return None if t is None else st.t - t


def local(st, t: Optional[float]) -> Optional[_dt.datetime]:
    return None if t is None else st.local(t)


def activity_row(st, v: SessionView) -> Dict[str, Any]:
    """pg_stat_activity 的一行(openGauss 列名)。"""
    return {
        "datid": db_oid(st, v.db), "datname": v.db, "pid": v.pid, "sessionid": v.sessionid, "lwtid": v.lwtid,
        "usename": v.user, "application_name": v.app, "client_addr": v.client_addr or None,
        "client_port": v.client_port if v.client_port >= 0 else None,
        "backend_start": st.local(v.backend_start), "xact_start": local(st, v.xact_start),
        "query_start": local(st, v.query_start), "state_change": st.local(v.state_change),
        "waiting": v.lock_wait is not None, "state": v.state, "query": v.query,
        "unique_sql_id": v.sql_id or 0, "query_id": v.sql_id or 0, "wait_status": v.wait.status,
        "wait_event": v.wait.event, "wait_event_type": v.wait.event_type,
    }


def blocker_pid(st, row: LockRow) -> Optional[int]:
    b = st.locks.blocker(row)
    return b.pid if b is not None else None


def is_client(v: SessionView) -> bool:
    """有客户端端口的会话(排除后台线程)。"""
    return v.kind != "background"
