"""实例身份:env.fingerprint、env.version_probe。

身份字段处处一致:版本取 st.model.identity.version,启动时刻取 st.instance_start,统计重置取 st.stats_reset,
主备取 st.is_standby(health.live_counters、health.overview、sqltune.version 用的是同一份)。
非默认参数计数与 MD5 按 env.fingerprint 的 SQL 同一算法从参数表(model/env_params.py)算,参数一变就变;
备库与主库参数一致,所以 MD5 一致。
"""
from __future__ import annotations

from typing import Any, Dict, List

from ..model import env_params
from . import projector
from .env_fmt import to_char

_TEMPLATES = ("template0", "template1")

# 关键系统视图 / 列 / 函数可用矩阵(GaussDB 505 集中式)。openGauss 源码里有的照写;GaussDB 私有的,
# 白名单脚本在现场用到过的(xlog_quantity、used_memory、gs_get_explain、gs_get_kernel_info)算有;
# 其余私有对象凭 GaussDB 文档目录写,标待核实。PG16 才有的 last_seq_scan / last_idx_scan 没有。
_RELS = (
    ("pg_catalog", "pg_object", "r"), ("pg_catalog", "pg_job", "r"), ("pg_catalog", "gs_asp", "r"),
    ("pg_catalog", "pg_statistic_history", "r"),     # 待核实
    ("pg_catalog", "pg_statistic_lock", "r"),        # 待核实
    ("pg_catalog", "gs_sql_limit", "r"),             # 待核实
    ("dbe_perf", "os_runtime", "v"), ("dbe_perf", "instance_time", "v"), ("dbe_perf", "statement", "v"),
    ("dbe_perf", "statement_history", "v"), ("dbe_perf", "memory_node_detail", "v"),
    ("snapshot", "snapshot", "r"), ("snapshot", "snap_global_config_settings", "r"),
    ("snapshot", "snap_summary_statement", "r"),
)
_COLS = (
    "pg_catalog.pg_stat_activity.xlog_quantity",
    "dbe_perf.statement_history.used_memory",
    "dbe_perf.statement_history.parent_query_id",       # 待核实
    "dbe_perf.statement_history.parent_unique_sql_id",  # 待核实
    "pg_catalog.pg_object.valid",                       # 待核实
)
_FUNCS = ("gs_get_explain", "gs_get_kernel_info", "gs_lwlock_status", "create_wdr_snapshot")


@projector("env.fingerprint")
def fingerprint(st, params):
    cnt, md5 = env_params.guc_fingerprint(st, st.t)
    return [{"version": st.model.identity.version, "start_time": to_char(st, st.instance_start),
             "in_recovery": 1 if st.is_standby else 0, "nondefault_guc_cnt": cnt, "guc_md5": md5,
             "stats_reset": to_char(st, st.stats_reset)}]


def _timezone(st) -> str:
    rows = {r.name: r for r in env_params.session_rows(st, st.t)}
    row = rows.get("TimeZone")
    return row.setting if row is not None else "PRC"


def _db_items(st) -> List[Dict[str, Any]]:
    out = []
    for db in st.model.catalog.databases:
        if db.name in _TEMPLATES:
            continue
        props = env_params.db_props(st, db.name)
        out.append({"item": "db_collate:%s" % db.name, "val": props["lc_collate"]})
        out.append({"item": "db_compat:%s" % db.name, "val": props["sql_compatibility"]})
    return out


@projector("env.version_probe")
def version_probe(st, params):
    rows = [{"item": "version", "val": st.model.identity.version},
            {"item": "start_time", "val": to_char(st, st.instance_start)},
            {"item": "db_now", "val": to_char(st, st.t)},
            {"item": "timezone", "val": _timezone(st)},
            {"item": "in_recovery", "val": "1" if st.is_standby else "0"}]
    rows += _db_items(st)
    rows += [{"item": "rel:%s.%s" % (n, r), "val": k} for n, r, k in _RELS]
    rows += [{"item": "col:%s" % c, "val": "1"} for c in _COLS]
    rows += [{"item": "func:%s" % f, "val": "1"} for f in _FUNCS]
    return sorted(rows, key=lambda r: r["item"])
