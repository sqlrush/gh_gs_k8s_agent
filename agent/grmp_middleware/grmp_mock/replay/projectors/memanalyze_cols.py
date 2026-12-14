"""memanalyze 家族 · 视图列探测(cols_bare / cols_qualified):pg_attribute 里某张表 / 视图的列名(按 attnum)。

本版(集中式)有哪些内存与资源监控视图、各有哪些列,照 openGauss 的系统视图定义写;pgxc_* 是分布式才有的视图,
集中式上不存在(待核实)。业务表的列来自世界 catalog(tables[].columns)。
"""
from __future__ import annotations

from typing import Dict, List, Tuple

from . import projector
from ._util import p_str

_MEM_DETAIL = ("nodename", "memorytype", "memorymbytes")
_THREAD_CTX = ("threadid", "tid", "thrdtype", "contextname", "level", "parent", "totalsize", "freesize", "usedsize")
_SESSION_CTX = ("sessid", "sesstype", "contextname", "level", "parent", "totalsize", "freesize", "usedsize")
_SHARED_CTX = ("contextname", "level", "parent", "totalsize", "freesize", "usedsize")
_SESSION_MEM = ("sessid", "init_mem", "used_mem", "peak_mem")
_WLM_HEAD = ("datid", "dbname", "schemaname", "nodename", "username", "application_name", "client_addr",
             "client_hostname", "client_port", "query_band")
_WLM_MEM = ("estimate_memory", "min_peak_memory", "max_peak_memory", "average_peak_memory", "memory_skew_percent",
            "spill_info", "min_spill_size", "max_spill_size", "average_spill_size", "spill_skew_percent", "min_dn_time",
            "max_dn_time", "average_dn_time", "dntime_skew_percent", "min_cpu_time", "max_cpu_time", "total_cpu_time",
            "cpu_skew_percent", "min_peak_iops", "max_peak_iops", "average_peak_iops", "iops_skew_percent", "warning",
            "queryid", "query", "query_plan", "node_group", "top_cpu_dn", "top_mem_dn")
_WLM_STAT = _WLM_HEAD + ("pid", "sessionid", "block_time", "start_time", "duration", "estimate_total_time",
                         "estimate_left_time", "enqueue", "resource_pool", "control_group") + _WLM_MEM
_WLM_HIST = _WLM_HEAD + ("block_time", "start_time", "finish_time", "duration", "estimate_total_time", "status",
                         "abort_info", "resource_pool", "control_group") + _WLM_MEM
_OP_TAIL = ("query_dop", "estimated_rows", "tuple_processed", "min_peak_memory", "max_peak_memory",
            "average_peak_memory", "memory_skew_percent", "min_spill_size", "max_spill_size", "average_spill_size",
            "spill_skew_percent", "min_cpu_time", "max_cpu_time", "total_cpu_time", "cpu_skew_percent", "warning")
_OP_STAT = ("queryid", "pid", "plan_node_id", "plan_node_name", "start_time", "duration", "status") + _OP_TAIL
_OP_HIST = ("queryid", "pid", "plan_node_id", "plan_node_name", "start_time", "duration") + _OP_TAIL
_ACTIVITY = ("datid", "datname", "pid", "sessionid", "usesysid", "usename", "application_name", "client_addr",
             "client_hostname", "client_port", "backend_start", "xact_start", "query_start", "state_change", "waiting",
             "enqueue", "state", "resource_pool", "query_id", "query", "connection_info", "unique_sql_id", "trace_id")
_STATEMENT = ("node_name", "node_id", "user_name", "user_id", "unique_sql_id", "query", "n_calls", "min_elapse_time",
              "max_elapse_time", "total_elapse_time", "n_returned_rows", "n_tuples_fetched", "n_tuples_returned",
              "n_tuples_inserted", "n_tuples_updated", "n_tuples_deleted", "n_blocks_fetched", "n_blocks_hit",
              "n_soft_parse", "n_hard_parse", "db_time", "cpu_time", "execution_time", "parse_time", "plan_time",
              "rewrite_time", "pl_execution_time", "pl_compilation_time", "data_io_time", "net_send_info",
              "net_recv_info", "net_stream_send_info", "net_stream_recv_info", "last_updated", "sort_count",
              "sort_time", "sort_mem_used", "sort_spill_count", "sort_spill_size", "hash_count", "hash_time",
              "hash_mem_used", "hash_spill_count", "hash_spill_size")

# (schema, 名字) → 列
VIEWS: Dict[Tuple[str, str], Tuple[str, ...]] = {
    ("pg_catalog", "gs_total_memory_detail"): _MEM_DETAIL, ("pg_catalog", "pv_total_memory_detail"): _MEM_DETAIL,
    ("dbe_perf", "global_memory_node_detail"): _MEM_DETAIL,
    ("pg_catalog", "gs_thread_memory_context"): _THREAD_CTX, ("pg_catalog", "pv_thread_memory_context"): _THREAD_CTX,
    ("pg_catalog", "gs_session_memory_detail"): _SESSION_CTX, ("pg_catalog", "pv_session_memory_detail"): _SESSION_CTX,
    ("pg_catalog", "gs_shared_memory_detail"): _SHARED_CTX, ("pg_catalog", "pv_shared_memory_detail"): _SHARED_CTX,
    ("dbe_perf", "session_memory"): _SESSION_MEM, ("pg_catalog", "gs_session_memory"): _SESSION_MEM,
    ("pg_catalog", "pg_stat_activity"): _ACTIVITY,
    ("pg_catalog", "gs_wlm_session_statistics"): _WLM_STAT, ("pg_catalog", "gs_wlm_session_history"): _WLM_HIST,
    ("pg_catalog", "gs_wlm_session_info"): _WLM_HIST,
    ("pg_catalog", "gs_wlm_operator_statistics"): _OP_STAT, ("pg_catalog", "gs_wlm_operator_history"): _OP_HIST,
    ("pg_catalog", "gs_wlm_operator_info"): _OP_HIST,
    ("dbe_perf", "statement"): _STATEMENT,
}


def _schemas(raw: str) -> List[str]:
    """'a', 'b' 这样的模式列表 → [a, b]。"""
    out = []
    for part in raw.split(","):
        name = part.strip().strip("'").strip()
        if name:
            out.append(name.lower())
    return out


def _table_cols(st, schema: str, relname: str) -> Tuple[str, ...]:
    for t in st.model.catalog.tables_in(st.db):
        if t.schema.lower() == schema and t.name.lower() == relname:
            return tuple(c for c, _typ in t.columns)
    return ()


def columns(st, schema: str, relname: str) -> Tuple[str, ...]:
    schema, relname = schema.lower(), relname.lower()
    return VIEWS.get((schema, relname)) or _table_cols(st, schema, relname)


@projector("memanalyze.cols_bare")
def cols_bare(st, params):
    relname = p_str(params, "relname")
    for schema in _schemas(p_str(params, "schemas", "'pg_catalog', 'public', 'dbe_perf'")):
        cols = columns(st, schema, relname)
        if cols:
            return [{"attname": c} for c in cols]
    return []


@projector("memanalyze.cols_qualified")
def cols_qualified(st, params):
    return [{"attname": c} for c in columns(st, p_str(params, "schema"), p_str(params, "relname"))]
