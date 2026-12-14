"""vacuum 家族 · 谁挡着回收:autovacuum worker、最老 xmin 的来源、pg_running_xacts、事务号水位、内核水位。

全部来自 model/memvac_xid 与 memvac_autovac:会话的 xmin 按 st.sessions 的事务开始时刻推,worker 会话由
SESSION_SOURCES 登记进 st.sessions(pg_stat_activity、pg_locks 里看到的是同一批),两阶段事务取 health.prepared_xacts。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from ..model import health_cfg, memvac_xid as xid
from . import projector
from ._util import p_int

_XACT_STATES = ("active", "idle in transaction")


def _age(st, t: Optional[float]) -> Optional[float]:
    return None if t is None else max(0.0, st.t - t)


def _self_pid(st) -> int:
    return st.self_view.pid


@projector("vacuum.autovac_workers")
def autovac_workers(st, params):
    return [{"pid": v.pid, "sessionid": v.sessionid, "xact_age_s": _age(st, v.xact_start), "query": v.query}
            for v in st.sessions if v.query.startswith("autovacuum:")]


def _long_xacts(st) -> List[Dict[str, Any]]:
    me = _self_pid(st)
    out = []
    for v in st.sessions:
        if v.xact_start is None or v.state not in _XACT_STATES or v.client_port < 0 or v.pid == me:
            continue
        detail = "usename=%s state=%s query=%s" % (v.user or "", v.state or "", (v.query or "")[:200])
        out.append({"source": "long_xact", "identifier": str(v.pid), "xmin_age_s": _age(st, v.xact_start),
                    "detail": detail})
    return out


def _prepared(st) -> List[Dict[str, Any]]:
    return [{"source": "prepared_xact", "identifier": p.gid, "xmin_age_s": _age(st, p.at),
             "detail": "owner=%s database=%s" % (p.owner, p.db)}
            for p in health_cfg.of(st).prepared if p.alive(st.t)]


def _slots(st) -> List[Dict[str, Any]]:
    out = []
    for name, xmin, cxmin, active in xid.slot_xmins(st):
        if xmin is None and cxmin is None:
            continue
        detail = "xmin=%s catalog_xmin=%s active=%s" % ("" if xmin is None else xmin, "" if cxmin is None else cxmin,
                                                        "true" if active else "false")
        out.append({"source": "replication_slot", "identifier": name, "xmin_age_s": None, "detail": detail})
    return out


@projector("vacuum.oldest_xmin")
def oldest_xmin(st, params):
    rows = _long_xacts(st) + _prepared(st) + _slots(st)
    # ORDER BY xmin_age_s DESC NULLS FIRST
    return sorted(rows, key=lambda r: (r["xmin_age_s"] is not None, -(r["xmin_age_s"] or 0.0), r["identifier"]))


@projector("vacuum.xmin_holder")
def xmin_holder(st, params):
    limit = p_int(params, "limit", 50)
    oldest = xid.oldest_xmin(st)
    me = _self_pid(st)
    rows = []
    for r in sorted(xid.running_xacts(st), key=lambda x: (x.xmin, x.view.pid)):
        v = r.view
        if v.pid == me:
            continue
        rows.append({"xact_id": str(v.pid), "xmin": str(r.xmin), "is_oldest": r.xmin == oldest,
                     "sessionid": str(v.sessionid), "pid": str(v.pid), "usename": v.user,
                     "application_name": v.app, "state": v.state, "xact_age_s": _age(st, v.xact_start),
                     "unique_sql_id": str(v.sql_id or 0), "query": (v.query or "")[:200],
                     "background": v.client_port < 0})
        if len(rows) >= limit:
            break
    return rows


@projector("vacuum.xid_lag")
def xid_lag(st, params):
    return [{"node": st.inst.node_name, "oldest_xmin": str(xid.oldest_xmin(st)), "next_xid": str(xid.next_xid(st))}]


@projector("vacuum.kernel_info")
def kernel_info(st, params):
    """gs_get_kernel_info():GaussDB 私有函数,指标名与语义都没有环境核实,只给与事务号水位一致的几项。(待核实)"""
    node, nxt, oldest = st.inst.node_name, xid.next_xid(st), xid.oldest_xmin(st)
    items = [("XACT", "next_xid", nxt), ("XACT", "oldest_xmin", oldest), ("XACT", "recent_global_xmin", oldest),
             ("XACT", "recent_global_data_xmin", oldest), ("UNDO", "global_recycle_xid", oldest),
             ("STANDBY", "standby_xmin", oldest if st.is_standby else 0)]
    return [{"node_name": node, "module": m, "name": n, "value": str(v)} for m, n, v in items]
