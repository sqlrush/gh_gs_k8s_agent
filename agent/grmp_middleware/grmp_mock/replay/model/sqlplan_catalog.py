"""计划家族读系统表的几条脚本:pg_class / pg_index / pg_attribute / pg_stats / pg_stat_user_tables / pg_settings / pg_proc。

口径(与其他家族同源):
  - 表大小:catalog(本体、索引、TOAST 曲线);pg_class 的 relpages / reltuples 取 st.table_stat(最近一次收集或清理时冻结);
    pg_relation_size 是此刻本体字节(分区表按各分区之和,待核实),pg_total_relation_size = 本体 + 索引 + TOAST。
  - 索引的 relpages / reltuples 冻结在最近一次收集 / 清理或建索引那一刻(sqlplan_stats.planner_index)。
  - 索引扫描次数:model/health_index.index_usage(pg_stat_user_indexes,自统计重置,与 health 家族同源)。
  - pg_settings:model/env_params.session_rows(env 家族同源,单位 / 来源 / 现值一致)。
  - format_type(atttypid, NULL) 不带长度;A 兼容库里 date 列实际是 timestamp(0),写 timestamp without time zone(待核实)。
  - size_mb 是 numeric 除法(replay/pgnum.pg_numeric_div,select_div_scale;录像:0.51562500000000000000、45.3359375000000000)。
"""
from __future__ import annotations

import decimal
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .. import pgnum
from . import env_params, health_index
from .catalog import PAGE, Table
from .sqlplan_stats import planner_index, planner_table

KEY_GUCS = ("work_mem", "maintenance_work_mem", "shared_buffers", "effective_cache_size", "random_page_cost",
            "seq_page_cost", "cpu_tuple_cost", "cpu_index_tuple_cost", "cpu_operator_cost", "block_size", "query_dop",
            "max_parallel_workers_per_gather", "from_collapse_limit", "join_collapse_limit", "geqo_threshold",
            "default_statistics_target")
_FORMAT_TYPE = {"varchar": "character varying", "varchar2": "character varying", "nvarchar2": "nvarchar2",
                "char": "character", "bpchar": "character", "character": "character", "int": "integer",
                "int4": "integer", "int8": "bigint", "int2": "smallint", "float8": "double precision",
                "float4": "real", "bool": "boolean", "timestamp": "timestamp without time zone",
                "timestamptz": "timestamp with time zone", "decimal": "numeric", "number": "numeric"}


def tables_named(st, names: Sequence[str]) -> List[Table]:
    want = {n.lower() for n in names}
    return [t for t in st.model.catalog.tables_in(st.db) if t.name.lower() in want and t.created <= st.t]


def tables_in_schema(st, schema: str) -> List[Table]:
    return sorted((t for t in st.model.catalog.tables_in(st.db) if t.schema == schema and t.created <= st.t),
                  key=lambda t: t.name)


def format_type(typ: str, compat: str = "A") -> str:
    base = typ.split("(")[0].strip().lower()
    if base == "date":
        return "timestamp without time zone" if compat == "A" else "date"
    return _FORMAT_TYPE.get(base, base)


def _compat(st, table: Table) -> str:
    db = st.model.catalog.database(table.db)
    return db.compat if db else "A"


# ---------------------------------------------------------------- numeric 除法(select_div_scale,全仓一份在 replay/pgnum.py)

_KB = decimal.Decimal("1024.0")


def mb_size(nbytes: float) -> decimal.Decimal:
    """bigint / 1024.0 / 1024.0:两次 numeric 除法,小数位随数量级变;给 Decimal,渲染时原样 str(同真后端)。"""
    return pgnum.pg_numeric_div(pgnum.pg_numeric_div(decimal.Decimal(int(nbytes)), _KB), _KB)


# ---------------------------------------------------------------- 各脚本的行

def table_row(st, t: Table) -> Dict[str, Any]:
    ts = st.table_stat(t.qualified)
    return {"nspname": t.schema, "relname": t.name, "relpages": float(ts.relpages), "reltuples": int(round(ts.reltuples)),
            "curpages": float(math.ceil(t.heap_bytes(st.t) / PAGE)), "relkind": "r", "size_mb": mb_size(t.total_bytes(st.t))}


def index_rows(st, t: Table) -> List[Dict[str, Any]]:
    pt = planner_table(st, t, st.t)
    out = []
    for ix in t.live_indexes(st.t):
        pix = planner_index(st, pt, ix, st.t)
        out.append({"schema_name": t.schema, "table_name": t.name, "index_name": ix.name,
                    "indisunique": 1 if (ix.unique or ix.primary) else 0, "indisprimary": 1 if ix.primary else 0,
                    "index_relpages": float(pix.relpages), "index_reltuples": int(round(pix.reltuples)),
                    "index_def": ix.definition()})
    return out


def _ts_text(st, t: Optional[float]) -> str:
    return "never" if t is None else st.local(t).strftime("%Y-%m-%d %H:%M:%S")


def freshness_row(st, t: Table) -> Dict[str, Any]:
    ts = st.table_stat(t.qualified)
    return {"schemaname": t.schema, "relname": t.name, "n_live_tup": int(ts.n_live_tup), "n_dead_tup": int(ts.n_dead_tup),
            "last_analyze": _ts_text(st, ts.last_analyze), "last_autoanalyze": _ts_text(st, ts.last_autoanalyze),
            "analyze_count": int(ts.analyze_count), "autoanalyze_count": int(ts.autoanalyze_count)}


def column_type_rows(st, t: Table, columns: Sequence[str]) -> List[Dict[str, Any]]:
    want = {c.lower() for c in columns}
    compat = _compat(st, t)
    return [{"schema_name": t.schema, "table_name": t.name, "attname": c, "type_name": format_type(typ, compat)}
            for c, typ in t.columns if c.lower() in want]


def review_index_rows(st, t: Table) -> List[Dict[str, Any]]:
    usage = health_index.index_usage(st, t)
    rows = []
    for ix in sorted(t.live_indexes(st.t), key=lambda i: i.name):
        use = usage.get(ix.name)
        rows.append({"schema": t.schema, "table": t.name, "name": ix.name, "columns": ",".join(ix.cols),
                     "is_unique": 1 if (ix.unique or ix.primary) else 0, "is_primary": 1 if ix.primary else 0,
                     "scans": int(math.floor(use.idx_scan + 1e-6)) if use else 0})
    return rows


def review_table_row(st, t: Table) -> Dict[str, Any]:
    fks = t.extra.get("foreign_keys") or []
    names = ",".join(str(f.get("name", f)) if isinstance(f, Mapping) else str(f) for f in fks)
    return {"schema": t.schema, "table": t.name, "has_pk": 1 if any(i.primary for i in t.live_indexes(st.t)) else 0,
            "fks": names, "columns": ",".join(c for c, _t in t.columns)}


def key_guc_rows(st) -> List[Dict[str, Any]]:
    rows = {r.name: r for r in env_params.session_rows(st, st.t, st.db)}
    return [{"name": n, "setting": rows[n].setting, "unit": rows[n].unit or ""} for n in sorted(KEY_GUCS) if n in rows]


def kernel_funcs(st) -> Dict[str, str]:
    """pg_proc 里 gs_get_explain / gs_get_kernel_info 的参数写法;世界 sqlplan.kernel_funcs 给,没写就是都没有。"""
    spec = (st.model.doc.section("sqlplan") or {}).get("kernel_funcs") or {}
    return {str(k): "" if v is None else str(v) for k, v in spec.items()}
