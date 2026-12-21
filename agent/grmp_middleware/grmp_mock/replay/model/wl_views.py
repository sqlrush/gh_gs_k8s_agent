"""白名单通用回答(v1.7.1)· 视图登记:视图名 → 「此刻全量行」的取法。

通用回答(replay/wl_generic.py)按条目正文认出数据来源视图,从这里取全量行灌进内存 SQLite,再执行替换参数后的正文。
每个取法 fn(st, ctx) 返回行(dict,键 = 视图的全部列,见 wl_columns),值给 Python 原生值。
时段类视图(gs_asp、statement_history、pg_query_audit)只取 ctx.window(场景秒)内的行,上限 ctx.max_rows。
"""
from __future__ import annotations

import dataclasses
from typing import Any, Callable, Dict, List, Tuple

from . import wl_columns, wl_views_acct as acct, wl_views_cat as cat, wl_views_sess as sess, wl_views_stat as stat
from . import wl_views_tbl as tbl

DEFAULT_WINDOW_S = 2 * 3600.0
MAX_WINDOW_ROWS = 200000


@dataclasses.dataclass(frozen=True)
class ViewCtx:
    window: Tuple[float, float] = (-DEFAULT_WINDOW_S, 0.0)
    max_rows: int = MAX_WINDOW_ROWS


Provider = Callable[[Any, ViewCtx], List[Dict[str, Any]]]

VIEWS: Dict[str, Provider] = {
    "pg_stat_activity": sess.activity_rows,
    "pg_locks": sess.lock_rows,
    "pg_thread_wait_status": sess.thread_wait_rows,
    "gs_asp": sess.asp_rows,
    "gs_session_memory_detail": sess.session_memory_rows,
    "gs_wlm_session_statistics": sess.wlm_rows,
    "pg_stat_database": stat.database_stat_rows,
    "pg_stat_database_conflicts": stat.conflict_rows,
    "pg_stat_bgwriter": stat.bgwriter_rows,
    "pg_settings": stat.settings_rows,
    "pg_prepared_xacts": stat.prepared_rows,
    "pg_stat_replication": stat.replication_rows,
    "pg_replication_slots": stat.slot_rows,
    "pg_stat_user_tables": tbl.user_table_rows,
    "pg_stat_user_indexes": tbl.user_index_rows,
    "pg_statio_user_tables": tbl.statio_rows,
    "pg_stat_xact_user_tables": tbl.xact_table_rows,
    "pg_stat_user_functions": tbl.function_rows,
    "pg_class": tbl.class_rows,
    "pg_namespace": tbl.namespace_rows,
    "statement_history": tbl.statement_history_rows,
    "pg_roles": acct.role_rows,
    "pg_database": acct.database_rows,
    "pg_query_audit": acct.audit_rows,
    "pg_stats": cat.stats_rows,
    "pg_proc": cat.proc_rows,
    "pg_job": cat.job_rows,
    "pg_job_proc": cat.job_proc_rows,
    "snapshot": cat.snapshot_rows,
    "snap_global_config_settings": cat.config_rows,
}
WINDOWED = frozenset({"gs_asp", "statement_history", "pg_query_audit"})
# 视图在库里的模式前缀(正文里写 pg_catalog.x / dbe_perf.x / snapshot.x 都认)
SCHEMAS = ("pg_catalog", "dbe_perf", "snapshot")
# 只能在 postgres 库查到数据的(GaussDB 官方文档:STATEMENT_HISTORY、GS_ASP 其它库中不存数据;
# WDR 快照表是 postgres 库 snapshot 模式下的普通表)
POSTGRES_ONLY = frozenset({"gs_asp", "statement_history", "snapshot", "snap_global_config_settings"})

missing = sorted(set(VIEWS) - set(wl_columns.COLUMNS))
if missing:
    raise RuntimeError("视图没有列定义:%s" % ", ".join(missing))


def rows(st, view: str, ctx: ViewCtx = ViewCtx()) -> List[Dict[str, Any]]:
    """某视图此刻的全量行,列按 wl_columns 的顺序补齐(取法没给的列为空)。"""
    if view in POSTGRES_ONLY and st.db != "postgres":
        return []
    cols = wl_columns.names(view)
    return [{c: r.get(c) for c in cols} for r in VIEWS[view](st, ctx)]


def known(view: str) -> bool:
    return view in VIEWS
