"""sqlreview 家族:某 schema 下的表与索引、按总耗时排的语句。sqlfetch / sqlreview 的 from_history、from_statement
与 explain 家族正文相同,登记在 projectors/explain.py。

- tables:pg_class 普通表(分区表在 openGauss 里也是 relkind 'r'),主键看有没有 primary 索引,外键取世界
  tables[].foreign_keys(没写就是没有),列按 attnum 顺序。
- indexes:此刻存在的索引,列按索引定义顺序,扫描次数取 model/health_index.index_usage(health 家族同源)。
- top_sql:dbe_perf.statement(model/history_stmt.counters_at,每个 (语句, 执行用户) 一行)按总耗时倒序。
"""
from __future__ import annotations

from ..model import history_stmt as hs
from ..model import sqlplan_catalog as cat
from . import _util as u
from . import projector


@projector("sqlreview.tables")
def tables(st, params):
    return [cat.review_table_row(st, t) for t in cat.tables_in_schema(st, u.p_str(params, "schema"))]


@projector("sqlreview.indexes")
def indexes(st, params):
    return [row for t in cat.tables_in_schema(st, u.p_str(params, "schema")) for row in cat.review_index_rows(st, t)]


@projector("sqlreview.top_sql")
def top_sql(st, params):
    limit = max(0, u.p_int(params, "limit", 50))
    rows = [c for c in hs.counters_at(st) if c.get("calls") > 0 and c.query and c.query.strip()]
    rows.sort(key=lambda c: (-c.get("elapsed_us"), c.sql_id, c.user))
    return [{"unique_sql_id": str(c.sql_id), "query": c.query} for c in rows[:limit]]
