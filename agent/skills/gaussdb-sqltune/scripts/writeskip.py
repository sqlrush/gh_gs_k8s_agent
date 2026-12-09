"""按 sql_id 调优时取回的是写语句(INSERT / UPDATE / DELETE / MERGE,含 INSERT … SELECT)的出口。

没有原始会话(走中间件)时,写语句的估算计划不取:中间件只受理只读语句的执行计划,原因写在
sqltune._guard_sql 的报错里,与 --sql-stdin 直接给写语句时的报错同一段话。
但「现状与趋势」(sqltrend:执行次数与耗时、按小时的趋势、执行历史里的计划指纹变化)不依赖 EXPLAIN,
照常给出;这是确定性结论,不是失败,退出码 0(与系统 SQL 跳过、存储过程改道一样)。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import json

import sqltrendmd

NEXT_STEP = ("写语句不取估算计划。要看它的查询部分怎么走,可把它改写成 SELECT(INSERT … SELECT 取其中的 SELECT,"
             "UPDATE / DELETE 取 WHERE 条件)后用 `--sql-stdin` 调优;执行历史里记下的当时真实执行的计划(有记录时)"
             "见下文 Plan Changes,也可用 gaussdb-explain `--sql-id` 查看。")


class WriteStatementSkipped(Exception):
    """按 sql_id 取回的是写语句:只给现状与趋势,不取估算计划。"""

    def __init__(self, sql_id: str, sql: str, keyword: str, reason: str, trend):
        super().__init__(reason)
        self.sql_id = sql_id
        self.sql = sql
        self.keyword = keyword
        self.reason = reason
        self.trend = trend


def report(exc: WriteStatementSkipped) -> str:
    head = ("# SQL Tune — 写语句(%s):只给现状与趋势,不取估算计划\n\n" % exc.keyword
            + "- SQL_ID: `%s`\n" % exc.sql_id
            + "- 原因: %s\n" % exc.reason
            + "- 下一步: %s\n\n" % NEXT_STEP)
    return head + "## SQL\n\n```sql\n%s\n```\n\n" % exc.sql.strip() + sqltrendmd.report(exc.trend)


def to_json(exc: WriteStatementSkipped) -> dict:
    return {"sql_id": exc.sql_id, "statement": exc.keyword, "plan_skipped": "write_statement",
            "reason": exc.reason, "next_step": NEXT_STEP, "original_sql": exc.sql,
            "trend": sqltrendmd.to_dict(exc.trend)}


def emit(exc: WriteStatementSkipped, fmt: str) -> int:
    """按输出格式打印,返回退出码 0(确定性结论,不是失败:现场 agent 把非零退出当可重试故障)。"""
    if fmt == "json":
        print(json.dumps(to_json(exc), ensure_ascii=False, indent=2))
    else:
        print(report(exc), end="")
    return 0
