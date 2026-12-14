"""过程内部 SQL 的估算计划:世界给了声明计划的用声明的,其余交给计划家族的同一个入口(sqlplan_engine.explain)。

声明计划写在 procedures[].statements[].plan(写法见 model/proc_world.py):一段 EXPLAIN 文本,或按时刻分段的几段
(from 起生效,取 ≤ 此刻的最后一段)。送来的 SQL 怎么算「对上」这条语句(技能把游标里的变量换成了样例值、
可能把表名补上了 schema):
  - 语句写了 match(表名列表):送来的 SQL 引用的表(按本库目录解析成 schema.表)正好是这几张;
  - 否则语句的 sql 在世界 sqls 里有正文:两边按计划家族的归一写法(常量与 $n 换成 ?、去掉 schema / 别名前缀)相同。
都对不上、或没有声明计划 → sqlplan_engine.explain,与 sqltune.plan_text / explain.plan_text 给同一条 SQL 的计划相同
(那边先按归一文本对世界 sqls 与 plans 小节,对不上再按代价自动生成;真库会报错的情形抛 PlanError)。
"""
from __future__ import annotations

from typing import FrozenSet, List, Optional

from . import proc_world
from .proc_world import Statement
from .sqlplan_sqltext import normalize, shape
from .sqlplan_stats import find_table


def table_set(st, text: str) -> FrozenSet[str]:
    """SQL 引用的、本库目录里有的表(schema.表,小写)。"""
    out = set()
    for ref in shape(text).tables:
        tb = find_table(st, ref.name, st.db)
        if tb is not None:
            out.add(tb.qualified.lower())
    return frozenset(out)


def _resolved(st, names) -> FrozenSet[str]:
    out = set()
    for name in names:
        tb = find_table(st, name, st.db)
        out.add(tb.qualified.lower() if tb is not None else str(name).lower())
    return frozenset(out)


def _matches(st, stmt: Statement, norm: str, tables: FrozenSet[str]) -> bool:
    if stmt.match:
        return bool(tables) and _resolved(st, stmt.match) == tables
    sql = st.sql_by_id(stmt.sql_id) if stmt.sql_id else None
    return sql is not None and normalize(sql.text) == norm


def declared_plan(st, sql_text: str) -> Optional[str]:
    """本库此刻已有的过程里,对上送来 SQL 的那条语句此刻的声明计划;没有返回 None。"""
    text = (sql_text or "").strip().rstrip(";").strip()
    if not text:
        return None
    candidates = [s for p in proc_world.of(st.model).in_db(st.db, st.t) for s in p.statements if s.plan_at(st.t)]
    if not candidates:
        return None
    norm, tables = normalize(text), table_set(st, text)
    for stmt in candidates:
        if _matches(st, stmt, norm, tables):
            return stmt.plan_at(st.t)
    return None


def plan_rows(plan: str) -> List[dict]:
    """EXPLAIN 每行一条结果(列名 QUERY PLAN)。"""
    return [{"QUERY PLAN": line} for line in plan.split("\n") if line.strip()]
