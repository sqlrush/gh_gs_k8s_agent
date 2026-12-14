"""过程调优的证据脚本:proctune.db_version / tables / indexes / column_stats / plan_text(_analyze) /
sql_from_history / sql_from_statement。

与 sqltune / sqlfetch 家族的同名脚本逐值一致 —— 两边调计划家族同一组模块,不各算各的:
  - db_version:st.model.identity.version(与 env.version_probe 同一个串)。
  - tables:model/sqlplan_catalog.table_row(relpages / reltuples 冻结在最近一次收集或清理(st.table_stat),
    curpages = 此刻本体页数,size_mb = pg_total_relation_size / 1024.0 / 1024.0,即 sqlplan_catalog.mb_size:
    replay/pgnum 的 numeric 除法出 Decimal,小数位随数量级(PG select_div_scale),formatting 原样 str)。分区表在 openGauss 里 relkind 仍是 'r'(待核实)。
  - indexes:model/sqlplan_catalog.index_rows,只取本脚本 SELECT 的列(本脚本不查索引的 relpages / reltuples)。
  - column_stats:model/sqlplan_colstats.pg_stats(最近一次收集的那一份,生成器是 model/proc_colstats)。
    以上三条按 relname / tablename IN (…) 匹配裸表名,只在本库(dbName)里找、此刻已建的表,同名表跨 schema 都返回。
  - plan_text / plan_text_analyze(模板里 ANALYZE 写死 false,两条结果相同):过程内部语句在世界里声明了计划的用声明的
    (model/proc_plan.py),其余与 explain / sqltune 同走 projectors/explain.explain_rows;真库会报错的
    (表不存在、语法错、带 $n)按 JDBC 报错原文回 400。
  - sql_from_history / sql_from_statement:model/sqlplan_stmt.from_history / from_statement(与 sqlfetch 同源)。
"""
from __future__ import annotations

from typing import Any, Dict, List

from ..model import proc_plan, sqlplan_colstats, sqlplan_stmt
from ..model import sqlplan_catalog as cat
from ..model.catalog import Table
from ..model.sqlplan_sqltext import quoted_names
from . import projector
from ._util import p_int
from .explain import explain_rows

INDEX_COLUMNS = ("schema_name", "table_name", "index_name", "indisunique", "indisprimary", "index_def")


def names_param(params) -> List[str]:
    """"'orders','items'" → ['orders', 'items'](两个单引号还原成一个)。"""
    return quoted_names(str(params.get("names") or ""))


def tables_named(st, names) -> List[Table]:
    return cat.tables_named(st, names)


@projector("proctune.db_version")
def db_version(st, params):
    return [{"version": st.model.identity.version}]


@projector("proctune.tables")
def tables(st, params):
    return [cat.table_row(st, t) for t in tables_named(st, names_param(params))]


@projector("proctune.indexes")
def indexes(st, params):
    return [{k: row[k] for k in INDEX_COLUMNS}
            for table in tables_named(st, names_param(params)) for row in cat.index_rows(st, table)]


def _stat_row(table: Table, cs) -> Dict[str, Any]:
    return {"schemaname": table.schema, "tablename": table.name, "attname": cs.attname, "n_distinct": cs.n_distinct,
            "null_frac": cs.null_frac, "avg_width": cs.avg_width, "correlation": cs.correlation,
            "most_common_vals": cs.most_common_vals or "", "most_common_freqs": cs.most_common_freqs or "",
            "histogram_bounds": cs.histogram_bounds or ""}


@projector("proctune.column_stats")
def column_stats(st, params):
    rows = []
    for table in tables_named(st, names_param(params)):
        rows.extend(_stat_row(table, cs) for cs in sqlplan_colstats.pg_stats(st, table, st.t))
    return rows


@projector("proctune.plan_text", "proctune.plan_text_analyze")
def plan_text(st, params):
    sql = str(params.get("sql") or "")
    declared = proc_plan.declared_plan(st, sql)
    if declared:
        return proc_plan.plan_rows(declared)
    return explain_rows(st, params, "text")


@projector("proctune.sql_from_history")
def sql_from_history(st, params):
    return sqlplan_stmt.from_history(st, p_int(params, "sid", -1))


@projector("proctune.sql_from_statement")
def sql_from_statement(st, params):
    return sqlplan_stmt.from_statement(st, p_int(params, "sid", -1))
