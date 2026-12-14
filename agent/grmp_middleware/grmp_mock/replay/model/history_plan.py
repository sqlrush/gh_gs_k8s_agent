"""语句执行历史里的执行计划(statement_history.query_plan),给 wdr.plan_in_window、diag.sql_plan_drift 用。

与 EXPLAIN 同源:直接取计划家族的 model/sqlplan_engine.history_query_plan —— 按这次执行开始时刻的表、索引、
统计信息选计划,常量打码成 '***',带这次执行的 actual;返回 "Datanode Name: <节点名>\n<计划正文>\n\n"。
工具语句(COMMIT、DDL、SET)、CALL、认不出表的语句给空串(脚本里 length(query_plan) > 0 会把它们滤掉)。
世界写法(plans 小节,以及兼容的 sqls[].plan / sqls[].plans)见 model/sqlplan_spec.py 的模块说明。
"""
from __future__ import annotations

from typing import Any

from . import sqlplan_engine


def plan_text(st, rec: Any) -> str:
    """一条执行历史记录的 query_plan。没有计划的语句给空串。"""
    return sqlplan_engine.history_query_plan(st, rec)
