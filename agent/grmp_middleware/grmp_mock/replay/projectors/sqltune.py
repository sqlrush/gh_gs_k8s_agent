"""sqltune 家族:估算计划(TEXT / JSON / YAML)、对象与统计信息、语句统计与执行历史、关键参数、版本。

- plan_text / plan_text_analyze / plan_json / plan_yaml:EXPLAIN (ANALYZE false, FORMAT …),model/sqlplan_engine;
  与 explain.plan_text 同一棵计划树。
- tables / indexes / column_stats / column_types / stats_freshness:model/sqlplan_catalog(pg_class、pg_index、
  pg_stats(与 proctune 同源)、pg_attribute、pg_stat_user_tables(st.table_stat))。
- stat_now / stat_trend / exec_history:model/sqlplan_stmt(dbe_perf.statement、snap_summary_statement、statement_history)。
- key_gucs:pg_settings(env 家族同源);version:version()。
from_history / from_statement 与 explain 家族正文相同,登记在 projectors/explain.py。
"""
from __future__ import annotations

from ..model import sqlplan_catalog as cat
from ..model import sqlplan_colstats as cs
from ..model import sqlplan_stmt as stm
from ..model.sqlplan_sqltext import quoted_names
from . import _util as u
from . import projector
from .explain import explain_rows
from .wdr_common import wdr_state


@projector("sqltune.plan_text", "sqltune.plan_text_analyze")
def plan_text(st, params):
    return explain_rows(st, params, "text")


@projector("sqltune.plan_json")
def plan_json(st, params):
    return explain_rows(st, params, "json")


@projector("sqltune.plan_yaml")
def plan_yaml(st, params):
    return explain_rows(st, params, "yaml")


def _names(params, key: str = "names"):
    return quoted_names(str(params.get(key) or ""))


@projector("sqltune.tables")
def tables(st, params):
    return [cat.table_row(st, t) for t in cat.tables_named(st, _names(params))]


@projector("sqltune.indexes")
def indexes(st, params):
    return [row for t in cat.tables_named(st, _names(params)) for row in cat.index_rows(st, t)]


@projector("sqltune.column_stats")
def column_stats(st, params):
    rows = []
    for t in cat.tables_named(st, _names(params)):
        for s in cs.pg_stats(st, t, st.t):
            rows.append({"schemaname": t.schema, "tablename": t.name, "attname": s.attname, "n_distinct": s.n_distinct,
                         "null_frac": s.null_frac, "avg_width": s.avg_width, "correlation": s.correlation,
                         "most_common_vals": s.most_common_vals or "", "most_common_freqs": s.most_common_freqs or "",
                         "histogram_bounds": s.histogram_bounds or ""})
    return rows


@projector("sqltune.column_types")
def column_types(st, params):
    cols = _names(params, "columns")
    return [row for t in cat.tables_named(st, _names(params, "tables")) for row in cat.column_type_rows(st, t, cols)]


@projector("sqltune.stats_freshness")
def stats_freshness(st, params):
    return [cat.freshness_row(st, t) for t in cat.tables_named(st, _names(params))]


@projector("sqltune.key_gucs")
def key_gucs(st, params):
    return cat.key_guc_rows(st)


@projector("sqltune.version")
def version(st, params):
    return [{"version": st.model.identity.version}]


@projector("sqltune.stat_now")
def stat_now(st, params):
    return stm.stat_now(st, u.p_int(params, "sid", 0))


@projector("sqltune.stat_trend")
def stat_trend(st, params):
    return stm.stat_trend(wdr_state(st), st, u.p_int(params, "sid", 0), u.p_int(params, "days", 7))


@projector("sqltune.exec_history")
def exec_history(st, params):
    return stm.exec_history(st, u.p_int(params, "sid", 0), u.p_int(params, "days", 7))
