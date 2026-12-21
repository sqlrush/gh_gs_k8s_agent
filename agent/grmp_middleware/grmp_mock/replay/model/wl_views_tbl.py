"""白名单通用回答(v1.7.1)· 本库对象类视图:pg_stat_user_tables / pg_stat_user_indexes / pg_statio_user_tables /
pg_stat_xact_user_tables / pg_stat_user_functions、pg_class / pg_namespace 与几个大小函数、语句执行历史(时段)。

表统计取核心 State.table_stat(活死元组、last_*、次数、计数器,与 perf.table_stat、vacuum.*、health.* 同源);
索引扫描取 health_index.index_usage(各索引之和 = 表的 idx_scan);函数统计取 topproc.proc_rows;大小取 catalog 的同一组
曲线(health.storage / env.top_tables 同源)。pg_stat_xact_user_tables 只统计执行本语句的这个事务,对用户表全为 0。
执行历史取 State.statement_history(与 diag.stmt_hist_series、memanalyze.sql_mem_history 同一批记录)。
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

from .. import noise
from ..identity import oid_for
from . import health_index, proc_catalog
from .catalog import PAGE
from .env_tablestats import tables_of
from .wl_views_acct import role_oid

PUBLIC_NS, CATALOG_NS = 2200, 11
SYSTEM_TABLES = (("pg_type", 1247), ("pg_attribute", 1249), ("pg_proc", 1255), ("pg_class", 1259),
                 ("pg_database", 1262))
_COUNTERS = ("seq_scan", "seq_tup_read", "idx_scan", "idx_tup_fetch", "n_tup_ins", "n_tup_upd", "n_tup_del",
             "n_tup_hot_upd")
_WRITES = ("n_tup_ins", "n_tup_upd", "n_tup_del")
CHANGE_LOOKBACK_S = 60.0


def _i(x: Optional[float]) -> Optional[int]:
    return None if x is None else int(math.floor(float(x) + 1e-6))


def ns_oid(schema: str) -> int:
    return PUBLIC_NS if schema == "public" else CATALOG_NS if schema == "pg_catalog" else oid_for("namespace", schema)


def _last_change(st, table) -> Optional[float]:
    """last_data_changed:最近一分钟有增删改的给刚才(按表确定的几秒前),否则取不到。"""
    now = st.table_stat(table.qualified).counters
    before = st.table_counters(table.qualified, st.t - CHANGE_LOOKBACK_S)
    if sum(now[k] for k in _WRITES) - sum(before[k] for k in _WRITES) < 1.0:
        return None
    return st.t - 0.4 - 4.0 * noise.unit("ldc", table.qualified, int(st.t))


def user_table_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    out = []
    for t in tables_of(st):
        s = st.table_stat(t.qualified)
        c = s.counters
        has_idx = bool(t.live_indexes(st.t))
        row = {"relid": t.oid, "schemaname": t.schema, "relname": t.name,
               **{k: _i(c[k]) for k in _COUNTERS}, "n_live_tup": s.n_live_tup, "n_dead_tup": s.n_dead_tup}
        if not has_idx:
            row.update(idx_scan=None, idx_tup_fetch=None)
        for k in ("last_vacuum", "last_autovacuum", "last_analyze", "last_autoanalyze"):
            row[k] = None if getattr(s, k) is None else st.local(getattr(s, k))
        row.update(vacuum_count=s.vacuum_count, autovacuum_count=s.autovacuum_count, analyze_count=s.analyze_count,
                   autoanalyze_count=s.autoanalyze_count)
        changed = _last_change(st, t)
        row["last_data_changed"] = None if changed is None else st.local(changed)
        out.append(row)
    return out


def user_index_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    out = []
    for t in tables_of(st):
        for name, use in health_index.index_usage(st, t).items():
            out.append({"relid": t.oid, "indexrelid": use.index.oid, "schemaname": t.schema, "relname": t.name,
                        "indexrelname": name, "idx_scan": _i(use.idx_scan), "idx_tup_read": _i(use.idx_tup_read),
                        "idx_tup_fetch": _i(use.idx_tup_fetch)})
    return out


def statio_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    out = []
    for t in tables_of(st):
        c = st.table_stat(t.qualified).counters
        has_idx, has_toast = bool(t.live_indexes(st.t)), t.toast.value(st.t) > 0
        out.append({"relid": t.oid, "schemaname": t.schema, "relname": t.name,
                    "heap_blks_read": _i(c["heap_blks_read"]), "heap_blks_hit": _i(c["heap_blks_hit"]),
                    "idx_blks_read": _i(c["idx_blks_read"]) if has_idx else None,
                    "idx_blks_hit": _i(c["idx_blks_hit"]) if has_idx else None,
                    "toast_blks_read": 0 if has_toast else None, "toast_blks_hit": 0 if has_toast else None,
                    "tidx_blks_read": 0 if has_toast else None, "tidx_blks_hit": 0 if has_toast else None})
    return out


def xact_table_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    """只统计执行本语句的事务:本语句只读系统视图,对用户表的计数全为 0(没有索引的表 idx_* 为空)。"""
    out = []
    for t in tables_of(st):
        has_idx = bool(t.live_indexes(st.t))
        row = {"relid": t.oid, "schemaname": t.schema, "relname": t.name, **{k: 0 for k in _COUNTERS}}
        if not has_idx:
            row.update(idx_scan=None, idx_tup_fetch=None)
        out.append(row)
    return out


def function_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    from ..projectors.topproc import proc_rows      # 投影器包依赖本模块所在的包,这里延迟导入
    return [{"funcid": r["_oid"], "schemaname": r["nspname"], "funcname": r["proname"], "calls": r["calls"],
             "total_time": float(r["total_ms"]), "self_time": float(r["self_ms"])} for r in proc_rows(st)]


# -- pg_class / pg_namespace 与大小函数 --------------------------------------------------------------

def class_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    owner = role_oid(st, st.model.identity.initial_user)
    out = [{"oid": oid, "relname": n, "relnamespace": CATALOG_NS, "relkind": "r", "reltuples": 0.0, "relpages": 0,
            "relowner": owner} for n, oid in SYSTEM_TABLES]
    for t in tables_of(st):
        s = st.table_stat(t.qualified)
        out.append({"oid": t.oid, "relname": t.name, "relnamespace": ns_oid(t.schema), "relkind": "r",
                    "reltuples": float(s.reltuples), "relpages": int(s.relpages), "relowner": role_oid(st, t.owner)})
        for ix in t.live_indexes(st.t):
            out.append({"oid": ix.oid, "relname": ix.name, "relnamespace": ns_oid(t.schema), "relkind": "i",
                        "reltuples": float(s.reltuples), "relpages": int(ix.size.value(st.t) // PAGE),
                        "relowner": role_oid(st, t.owner)})
    return out


def namespace_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    owner = role_oid(st, st.model.identity.initial_user)
    procs = {p.schema for p in proc_catalog.procs_in(st)}          # pg_proc.pronamespace 也要连得上
    schemas = sorted({t.schema for t in tables_of(st)} | procs | {"public"})
    out = [{"oid": CATALOG_NS, "nspname": "pg_catalog", "nspowner": owner}]
    return out + [{"oid": ns_oid(s), "nspname": s, "nspowner": owner} for s in schemas]


def relation_size(st, oid: Any, kind: str) -> Optional[int]:
    """pg_total_relation_size / pg_relation_size / pg_table_size / pg_indexes_size(按 OID;认不出的给空)。"""
    try:
        key = int(oid)
    except (TypeError, ValueError):
        return None
    for t in st.model.catalog.tables_in(st.db):
        if t.oid == key:
            sizes = {"total": t.total_bytes(st.t), "relation": t.heap_bytes(st.t),
                     "table": t.heap_bytes(st.t) + t.toast.value(st.t), "indexes": t.index_bytes(st.t)}
            return int(sizes[kind])
        for ix in t.live_indexes(st.t):
            if ix.oid == key:
                return 0 if kind == "indexes" else int(ix.size.value(st.t))
    return 0 if key < 16384 else None


def database_size(st, key: Any) -> Optional[int]:
    from ..projectors.health_schema import db_size     # 与 health.storage 同一个口径
    for d in st.model.catalog.databases:
        if str(key) in (d.name, str(d.oid)):
            return db_size(st, d)
    return None


# -- 语句执行历史(时段)--------------------------------------------------------------------------------

def _stmt_row(st, rec, threshold_us: int) -> Dict[str, Any]:
    db_us = int(rec.duration_ms * 1000)
    parse, plan = min(int(db_us * 0.02), 2000), min(int(db_us * 0.03), 5000)
    kind = st.model.sql_kinds.get(rec.sql_id, ("select", ()))[0]
    rows = _i(rec.rows) or 0
    lock_us, lw_us = int(rec.lock_ms * 1000), int(rec.lwlock_ms * 1000)
    schema = next(iter((st.model.sql_kinds.get(rec.sql_id, ("", ()))[1] or ("public.x",))), "public.x").split(".")[0]
    return {"db_name": rec.db, "schema_name": schema, "origin_node": 0, "user_name": rec.user,
            "application_name": rec.app, "client_addr": rec.client or None, "client_port": None,
            "unique_query_id": rec.sql_id, "debug_query_id": 72000000000000000 + rec.sql_id % 100000 * 1000,
            "query": rec.text, "start_time": st.local(rec.start), "finish_time": st.local(rec.finish),
            "slow_sql_threshold": threshold_us,
            "transaction_id": 9_870_000_000 + int(noise.unit("sh-xid", rec.sql_id, rec.pid, rec.start) * 9e6),
            "thread_id": rec.pid, "session_id": rec.pid, "n_soft_parse": 1, "n_hard_parse": 0, "query_plan": None,
            "n_returned_rows": rows if kind == "select" else 0, "n_tuples_fetched": rows, "n_tuples_returned": rows,
            "n_tuples_inserted": rows if kind == "insert" else 0, "n_tuples_updated": rows if kind == "update" else 0,
            "n_tuples_deleted": rows if kind == "delete" else 0,
            "n_blocks_fetched": _i(rec.blks_read + rec.blks_hit), "n_blocks_hit": _i(rec.blks_hit), "db_time": db_us,
            "cpu_time": int(rec.cpu_ms * 1000), "execution_time": max(0, db_us - parse - plan), "parse_time": parse,
            "plan_time": plan, "rewrite_time": min(int(db_us * 0.005), 500), "pl_execution_time": 0,
            "pl_compilation_time": 0, "data_io_time": int(rec.io_ms * 1000), "net_send_info": None,
            "net_recv_info": None, "net_stream_send_info": None, "net_stream_recv_info": None, "lock_count": 4,
            "lock_time": lock_us + 12, "lock_wait_count": 1 if lock_us else 0, "lock_wait_time": lock_us,
            "lock_max_count": 3, "lwlock_count": 12, "lwlock_wait_count": 1 if lw_us else 0,
            "lwlock_time": lw_us + 6, "lwlock_wait_time": lw_us, "details": None,
            "is_slow_sql": db_us >= threshold_us, "trace_id": None, "advise": None}


LATE_FINISH_S = 3600.0


def statement_history_rows(st, ctx) -> List[Dict[str, Any]]:
    """窗口(ctx.window)内开始的执行记录:取结束在 [起, 止 + 1 小时] 的,再按开始时刻过滤(同 diag.stmt_hist_series)。"""
    a, b = ctx.window
    threshold = int(st.retention.stmt_threshold_ms * 1000)
    out = []
    for rec in st.statement_history(a, b + LATE_FINISH_S):
        if a <= rec.start <= b:
            out.append(_stmt_row(st, rec, threshold))
            if len(out) >= ctx.max_rows:
                break
    return out
