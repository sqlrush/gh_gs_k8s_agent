"""白名单通用回答(v1.7.1)· 会话类视图「此刻全量行」:pg_stat_activity、pg_locks、pg_thread_wait_status、gs_asp(时段)、
gs_session_memory_detail、gs_wlm_session_statistics。

全部组合已有家族的同一份数据,不另造事实:会话 = st.sessions(含 GRMP 自己这一条);锁 = realtime_locks.pg_locks
(锁图 + 表锁带出的索引锁)与采集会话自己的系统对象锁;线程等待 = realtime_locks.wait_rows;活跃会话采样 =
history_asp.sample_views(与 diag.asp_* 同一批样本);会话内存 = memvac_mem / memvac_ctx 的同一本账;资源管理视图 =
memvac_wlm.running。值给 Python 原生值(时间是本地 datetime),由通用回答统一渲染。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..projectors import _util as u
from . import history_asp, memvac_ctx, memvac_mem, memvac_wlm
from . import realtime_asp as ra
from . import realtime_locks as rl
from .session_types import SessionView
from .wl_views_acct import role_oid

GLOBAL_SESSIONID = "0:0#0"
# 采集会话自己查询时锁住的系统对象(realtime_locks.SELF_CATALOG_LOCKS)的 OID:系统表取 openGauss 固定号,视图号待核实
CATALOG_OIDS = {"pg_class": 1259, "pg_authid": 1260, "pg_database": 1262, "pg_locks": 11630, "pg_stat_activity": 11702}
SHARED_CATALOGS = frozenset({"pg_authid", "pg_database"})
RESOURCE_POOL = "default_pool"


def _addr(v: SessionView) -> Optional[str]:
    return v.client_addr or None


def _port(v: SessionView) -> Optional[int]:
    return v.client_port if v.client_port >= 0 else None


def activity_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    """pg_stat_activity:此刻全部会话(含后台线程与 GRMP 自己这一条),按会话开始时刻、线程号。"""
    waiting = {w.session.key for w in st.locks.waiting()}
    out = []
    for v in sorted(st.sessions, key=lambda x: (x.backend_start, x.pid)):
        out.append({"datid": u.db_oid(st, v.db), "datname": v.db, "pid": v.pid, "sessionid": v.sessionid,
                    "usesysid": role_oid(st, v.user), "usename": v.user, "application_name": v.app,
                    "client_addr": _addr(v), "client_hostname": None, "client_port": _port(v),
                    "backend_start": st.local(v.backend_start), "xact_start": u.local(st, v.xact_start),
                    "query_start": u.local(st, v.query_start), "state_change": st.local(v.state_change),
                    "waiting": v.key in waiting, "enqueue": None, "state": v.state, "resource_pool": RESOURCE_POOL,
                    "query_id": v.sql_id or 0, "query": v.query, "connection_info": None,
                    "unique_sql_id": v.sql_id or 0, "trace_id": None})
    return out


def _lock_ids(st, r) -> Dict[str, Any]:
    """pg_locks 里随锁类型而变的那几列:库 / 表 OID、页 / 行、事务号、虚拟事务号。"""
    lock, view = r.lock, r.session
    out: Dict[str, Any] = {"database": None, "relation": None, "page": None, "tuple": None, "virtualxid": None,
                           "transactionid": None}
    if lock.locktype in ("relation", "tuple", "page", "extend"):
        ident = rl.rel_ident(st, lock.relation)
        if ident is not None:
            out.update(database=ident.db_oid, relation=ident.oid)
        else:                       # 采集会话自己的系统对象锁:共享系统表的库号为 0
            out.update(database=0 if lock.relation in SHARED_CATALOGS else u.db_oid(st, st.db),
                       relation=CATALOG_OIDS.get(lock.relation, 0))
        if lock.locktype == "tuple":
            page, off = u._row_id(lock.xid_of)  # noqa: SLF001 —— 与锁标签同一个解析
            out.update(page=page, tuple=off)
    elif lock.locktype == "transactionid":
        out["transactionid"] = u.xid_of(st, lock.xid_of)
    elif lock.locktype == "virtualxid":
        owner = next((s for s in st.sessions if s.key == lock.xid_of), view)
        out["virtualxid"] = u.vxid_of(owner)
    return out


def lock_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    """pg_locks:锁图的全部行(含索引锁)+ 采集会话自己的系统对象锁。"""
    out = []
    for r in rl.pg_locks(st) + rl.self_catalog_rows(st):
        v = r.session
        row = {"locktype": r.lock.locktype, **_lock_ids(st, r), "bucket": None, "classid": None, "objid": None,
               "objsubid": None, "virtualtransaction": u.vxid_of(v), "pid": v.pid, "sessionid": v.sessionid,
               "mode": r.lock.mode, "granted": bool(r.granted), "fastpath": False,
               "locktag": rl.locktag(st, r.lock, v), "global_sessionid": GLOBAL_SESSIONID}
        out.append(row)
    return out


def thread_wait_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    """pg_thread_wait_status:每个会话一行(含采集会话自己);等锁的 wait_status 为 acquire lock。"""
    out = []
    for w in rl.wait_rows(st):
        v = w.view
        out.append({"node_name": st.inst.node_name, "db_name": v.db, "thread_name": v.app, "query_id": v.sql_id or 0,
                    "tid": v.pid, "sessionid": v.sessionid, "lwtid": v.lwtid, "psessionid": None, "tlevel": 0,
                    "smpid": 0, "wait_status": w.status, "wait_event": w.event,
                    "locktag": rl.locktag(st, w.lock, v) if w.lock is not None else None,
                    "lockmode": w.lockmode or None, "block_sessionid": w.block_sessionid,
                    "global_sessionid": GLOBAL_SESSIONID})
    return out


# -- gs_asp(时段) --------------------------------------------------------------------------

def _sample_id(st, t: float) -> int:
    """样本号:自实例启动按采样间隔递增(同一时刻处处同号)。"""
    return 1 + int(round((t - st.instance_start) / max(1.0, st.retention.asp_interval)))


def _asp_lock(st, v: SessionView, t: float) -> Tuple[Optional[str], Optional[str], Optional[int]]:
    if v.lock_wait is None:
        return None, None, None
    graph = st.lock_graph_at(t)
    row = next((w for w in graph.waiting() if w.session.key == v.key), None)
    blocker = graph.blocker(row) if row is not None else None
    bsid = blocker.session.sessionid if blocker is not None and blocker.session.sessionid != v.sessionid else None
    return rl.locktag(st, v.lock_wait, v), v.lock_wait.mode, bsid


def _asp_row(st, t: float, v: SessionView) -> Dict[str, Any]:
    tag, mode, bsid = _asp_lock(st, v, t)
    oid = role_oid(st, v.user)
    return {"sampleid": _sample_id(st, t), "sample_time": st.local(t), "need_flush_sample": True,
            "databaseid": u.db_oid(st, v.db), "thread_id": v.pid, "sessionid": v.sessionid,
            "start_time": st.local(v.backend_start), "event": ra.asp_event(v), "lwtid": v.lwtid, "psessionid": None,
            "tlevel": 0, "smpid": 0, "userid": oid, "application_name": v.app, "client_addr": _addr(v),
            "client_hostname": None, "client_port": _port(v), "query_id": v.sql_id or 0,
            "unique_query_id": v.sql_id or 0, "user_id": oid, "cn_id": -1, "unique_query": v.query,
            "locktag": tag, "lockmode": mode, "block_sessionid": bsid,
            "wait_status": "acquire lock" if v.lock_wait is not None else v.wait.status,
            "global_sessionid": GLOBAL_SESSIONID, "xact_start_time": u.local(st, v.xact_start),
            "query_start_time": u.local(st, v.query_start), "state": v.state}


def asp_rows(st, ctx) -> List[Dict[str, Any]]:
    """gs_asp:窗口内(ctx.window,场景秒)落表的样本,与 diag.asp_* 同一批会话。行数上限见 ctx.max_rows。"""
    a, b = ctx.window
    out: List[Dict[str, Any]] = []
    for t in st.asp_times(a, b):
        for v in history_asp.sample_views(st, t):
            out.append(_asp_row(st, t, v))
            if len(out) >= ctx.max_rows:
                return out
    return out


# -- 内存与资源管理 -----------------------------------------------------------------------------

def _levels(ctxs: Sequence[memvac_ctx.Ctx]) -> Dict[str, int]:
    names = {c.name: c.parent for c in ctxs}
    out: Dict[str, int] = {}
    for c in ctxs:
        depth, cur, seen = 0, c.parent, set()
        while cur in names and cur not in seen:
            seen.add(cur)
            depth += 1
            cur = names[cur]
        out[c.name] = depth
    return out


def session_memory_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    """gs_session_memory_detail:每会话的内存上下文(各会话上下文之和 = memanalyze.session 的会话内存)。"""
    out = []
    for m in sorted(memvac_mem.session_mems(st), key=lambda x: x.sessid):
        ctxs = memvac_ctx.session_contexts(st, m, expand=True)
        levels = _levels(ctxs)
        for c in ctxs:
            out.append({"sessid": m.sessid, "sesstype": m.sesstype, "contextname": c.name, "level": levels[c.name],
                        "parent": c.parent or None, "totalsize": c.total, "freesize": c.free,
                        "usedsize": max(0, c.total - c.free)})
    return out


def _wlm_row(st, s: memvac_wlm.WlmStmt) -> Dict[str, Any]:
    v = st.session_by_pid(s.pid)
    dur = s.duration_ms(st.t)
    cpu = int(round(dur * 0.8))
    return {"datid": u.db_oid(st, v.db) if v else None, "dbname": v.db if v else None, "schemaname": "public",
            "nodename": st.inst.node_name, "username": v.user if v else None, "application_name": v.app if v else None,
            "client_addr": _addr(v) if v else None, "client_hostname": None, "client_port": _port(v) if v else None,
            "query_band": None, "pid": s.pid, "sessionid": v.sessionid if v else s.pid, "block_time": 0,
            "start_time": st.local(s.start), "duration": dur, "estimate_total_time": dur, "estimate_left_time": 0,
            "enqueue": None, "resource_pool": RESOURCE_POOL, "control_group": "DefaultClass:Medium",
            "estimate_memory": s.estimate_mb, "min_peak_memory": s.peak_mb, "max_peak_memory": s.peak_mb,
            "average_peak_memory": s.peak_mb, "memory_skew_percent": 0, "spill_info": "None", "min_spill_size": 0,
            "max_spill_size": 0, "average_spill_size": 0, "spill_skew_percent": 0, "min_dn_time": dur,
            "max_dn_time": dur, "average_dn_time": dur, "dntime_skew_percent": 0, "min_cpu_time": cpu,
            "max_cpu_time": cpu, "total_cpu_time": cpu, "cpu_skew_percent": 0, "min_peak_iops": 0,
            "max_peak_iops": 0, "average_peak_iops": 0, "iops_skew_percent": 0, "warning": None,
            "queryid": s.queryid, "query": s.query, "query_plan": None, "node_group": "installation",
            "top_cpu_dn": None, "top_mem_dn": None}


def wlm_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    """gs_wlm_session_statistics:此刻在执行、代价达标的语句(与 memanalyze.wlm_sql 同一批)。"""
    return [_wlm_row(st, s) for s in sorted(memvac_wlm.running(st), key=lambda x: (x.start, x.pid))]
