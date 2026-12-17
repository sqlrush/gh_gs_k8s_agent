"""白名单通用回答(v1.7.1)· 统计类视图「此刻全量行」:库级统计、恢复冲突、后台写、参数、两阶段事务、复制、复制槽、
表 / 索引 / IO / 当前事务统计、函数统计、pg_class 与 pg_namespace(按表汇总空间)、语句执行历史(时段)。

数据都取已有家族的同一份:库级 = State.db_stat(与 perf.db_stat、wdr 同源),冲突分项 = model/wl_world(总数 =
pg_stat_database.conflicts),后台写 = State.bgwriter,参数 = env_params.session_rows(与 config.settings 同源),
两阶段事务 = health_cfg.prepared,复制 = health_repl(与 health.replication / wal_slots 同源),表统计 = State.table_stat,
索引扫描 = health_index.index_usage(各索引之和 = 表的 idx_scan),函数 = topproc.proc_rows,大小 = catalog 的同一组曲线,
执行历史 = State.statement_history(与 diag.stmt_hist_series 同一批记录)。
"""
from __future__ import annotations

import math
from typing import Any, Dict, List

from .. import noise
from ..projectors import _util as u
from . import health_cfg, health_repl as hr, realtime_stats, wl_world
from .env_params import session_rows
from .instance import format_lsn
from .session_types import thread_id
from .wl_views_acct import role_oid

PUBLIC_NS = 2200
CATALOG_NS = 11


def _i(x: float) -> int:
    return int(math.floor(float(x) + 1e-6))


def database_stat_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    out = []
    for d in st.model.catalog.databases:
        s = st.db_stat(d.name)
        row = {k: _i(s[k]) for k in ("numbackends", "xact_commit", "xact_rollback", "blks_read", "blks_hit",
                                      "tup_returned", "tup_fetched", "tup_inserted", "tup_updated", "tup_deleted",
                                      "conflicts", "temp_files", "temp_bytes", "deadlocks")}
        out.append({"datid": d.oid, "datname": d.name, **row, "blk_read_time": round(float(s["blk_read_time"]), 3),
                    "blk_write_time": round(float(s["blk_write_time"]), 3), "stats_reset": st.local(s["stats_reset"])})
    return out


def conflict_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    out = []
    for d in st.model.catalog.databases:
        c = wl_world.conflict_counts(st.model, st.inst.name, d.name, st.t, st.stats_reset, st.is_standby)
        out.append({"datid": d.oid, "datname": d.name, **{"confl_" + k: v for k, v in c.items()}})
    return out


def bgwriter_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    return [realtime_stats.bgwriter_row(st)]


def settings_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    out = []
    for r in session_rows(st, st.t, st.db):
        d = r.as_dict()
        out.append({c: d.get(c) or None for c in ("name", "setting", "unit", "category", "short_desc", "context",
                                                   "vartype", "source", "min_val", "max_val", "enumvals", "boot_val",
                                                   "reset_val")})
        out[-1].update(setting=d.get("setting", ""), extra_desc=None, sourcefile=None, sourceline=None)
    return out


def prepared_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    out = []
    for p in health_cfg.of(st).prepared:
        if p.alive(st.t):
            xid = 9_870_000_000 + int(noise.unit("2pc", p.gid) * 9_000_000)
            out.append({"transaction": xid, "gid": p.gid, "prepared": st.local(p.at), "owner": p.owner,
                        "database": p.db})
    return out


# -- 复制 -----------------------------------------------------------------------------------------

def _since(spec: hr.StandbySpec, st) -> float:
    """walsender 的 backend_start:最近一次从断开恢复的时刻,没断过取实例启动后 20 秒。"""
    start = st.instance_start + 20.0
    for at, val in spec.states:
        if at <= st.t and val != hr.DOWN and at > start:
            start = at
    return start


def replication_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    if st.is_standby:
        return []
    specs = [s for s in hr.standby_specs(st.model.doc) if s.state(st.t) != hr.DOWN]
    names = st.param("synchronous_standby_names", "") or ""
    states = hr.sync_states(names, [s.node for s in specs])
    _kind, _num, listed = hr._parse_names(names)    # noqa: SLF001 —— 同 sync_states 的名单解析
    user = st.model.identity.initial_user
    out = []
    for s in specs:
        p = hr.positions(st.im, s, st.t)
        prio = listed.index(s.node) + 1 if s.node in listed else (1 if "*" in listed else 0)
        out.append({"pid": thread_id("walsender", st.inst.name, s.node), "usesysid": role_oid(st, user),
                    "usename": user, "application_name": s.node, "client_addr": s.addr, "client_hostname": None,
                    "client_port": 30000 + int(noise.unit("walport", s.node) * 30000),
                    "backend_start": st.local(_since(s, st)), "state": s.state(st.t),
                    "sender_sent_location": format_lsn(p.sent), "receiver_write_location": format_lsn(p.write),
                    "receiver_flush_location": format_lsn(p.flush), "receiver_replay_location": format_lsn(p.replay),
                    "sync_priority": prio, "sync_state": states[s.node]})
    return out


def slot_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    if st.is_standby:
        return []
    out = []
    for s in hr.slots_at(st.im, st.model.doc, st.t):
        spec = s.spec
        logical = spec.type == "logical"
        out.append({"slot_name": spec.name, "plugin": spec.plugin or None, "slot_type": spec.type,
                    "datoid": u.db_oid(st, spec.database) if logical else None,
                    "database": spec.database if logical else None, "active": bool(s.active), "xmin": spec.xmin,
                    "catalog_xmin": spec.catalog_xmin, "restart_lsn": s.restart_lsn, "dummy_standby": False,
                    "confirmed_flush": s.restart_lsn if logical else None})
    return sorted(out, key=lambda r: r["slot_name"])
