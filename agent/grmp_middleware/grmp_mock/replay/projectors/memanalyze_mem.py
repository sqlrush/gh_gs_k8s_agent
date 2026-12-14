"""memanalyze 家族 · 内存账:实例(gs_total_memory_detail)、会话(dbe_perf.session_memory)、
会话上下文(gs_session_memory_detail 的按名汇总与每会话前几名)、pg_stat_activity、内存相关参数。

数据都来自 model/memvac_mem 与 memvac_ctx 的同一本账:会话内存 = SessionView.mem_mb,
动态已用 = 共享上下文 + 会话之和,上下文分项之和 = 会话内存(字节)。
"""
from __future__ import annotations

from typing import Any, Dict, List

from ..model import memvac_ctx, memvac_mem
from . import projector
from ._util import activity_row, p_int

# memanalyze.gucs 列出的参数(enable_dynamic_workload 本版没有,不出现)与统一环境没写时的取值(openGauss 默认值)
GUC_DEFAULTS: Dict[str, str] = {
    "enable_memory_limit": "on", "enable_resource_record": "off", "enable_resource_track": "on",
    "maintenance_work_mem": "65536", "max_connections": "200", "max_process_memory": "12582912",
    "memory_tracking_mode": "none", "query_max_mem": "0", "query_mem": "0", "resource_track_cost": "100000",
    "resource_track_duration": "60", "resource_track_level": "query", "shared_buffers": "1024",
    "use_workload_manager": "on", "work_mem": "65536",
}
_ACTIVITY_COLS = ("sessionid", "pid", "usename", "application_name", "state", "query", "unique_sql_id")


@projector("memanalyze.instance")
def instance(st, params):
    return [{"memorytype": name, "memorymbytes": mb} for name, mb in memvac_mem.detail_rows(st)]


@projector("memanalyze.session")
def session(st, params):
    limit = p_int(params, "limit", 50)
    mems = sorted(memvac_mem.session_mems(st), key=lambda m: (-m.peak_mb, m.sessid))
    return [{"sessid": m.sessid, "init_mem": m.init_mb, "used_mem": m.used_mb, "peak_mem": m.peak_mb}
            for m in mems[:max(0, limit)]]


@projector("memanalyze.context")
def context(st, params):
    limit = p_int(params, "limit", 50)
    totals = memvac_ctx.context_totals(st)
    names = sorted(totals, key=lambda n: (-totals[n][2], n))
    return [{"contextname": n, "totalsize": totals[n][0], "freesize": totals[n][1], "usedsize": totals[n][2]}
            for n in names[:max(0, limit)]]


@projector("memanalyze.session_ctx_top")
def session_ctx_top(st, params):
    per_session = p_int(params, "per_session", 10)
    limit = p_int(params, "limit", 50)
    out: List[Dict[str, Any]] = []
    if per_session <= 0 or limit <= 0:
        return out
    for m in sorted(memvac_mem.session_mems(st), key=lambda x: (-x.total_bytes, x.sessid)):
        ctxs = sorted(memvac_ctx.session_contexts(st, m, expand=True), key=lambda c: -c.total)[:per_session]
        for c in ctxs:
            out.append({"sessid": m.sessid, "sesstype": m.sesstype, "contextname": c.name, "parent": c.parent,
                        "totalsize": c.total, "usedsize": c.used, "sess_total": m.total_bytes})
            if len(out) >= limit:
                return out
    return out


@projector("memanalyze.activity")
def activity(st, params):
    return [{k: row[k] for k in _ACTIVITY_COLS} for row in (activity_row(st, v) for v in st.sessions)]


@projector("memanalyze.gucs")
def gucs(st, params):
    return [{"name": n, "setting": st.param(n, d)} for n, d in sorted(GUC_DEFAULTS.items())]
