"""按 sql_id 调优时取不到估算计划的两个出口(v1.6.2)。

1. 对象在别的库(要诊断的库与取数的库不同):按 SQL 历史里的真实执行计划出分析(history_tune);
   历史里也没有就说明库不对、退出码 1。见 misplaced_exit,原样从 sqltune.main 挪来。
2. 其余取计划报错(EXPLAIN 报对象不存在,或取计划 / 表统计的别的报错):现状与趋势(sqltrend:执行次数与耗时、
   按小时的趋势、执行历史里记下的计划)不依赖 EXPLAIN,照常给出,Execution Plan 一节写明取不到的原因。
   与写语句那条路(writeskip)同一做法,退出码 0。修前整条调优退出 1、标准输出为空,
   报错提示里却写着「不影响其余部分」。现状与趋势也一样都取不到时不降级,按原报错退出。
降级不看报错里写没写 schema、写的是哪个对象:原报错(含 sqltune 附的说明)原样给出。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import json
import sys
from typing import Optional

import history_tune
import sqltrend
import sqltrendmd
from common import exec_db

PLAN_SKIPPED = "explain_failed"
NEXT_STEP = ("取不到计划的原因见 Execution Plan 一节的原报错。报错后附的「补充」是按「表名不带 schema」推测的处理办法,"
             "不一定适用:先核对报错里的对象在不在这个库、SQL 里的表名写没写 schema,不要直接照着改 search_path。"
             "这条语句当时真实执行的计划(执行历史有记录时)见下文 Plan Changes,也可用 gaussdb-explain `--sql-id` 查看。")
PLAN_NOTE = ("这次没取到估算计划:取计划(EXPLAIN)或随后的表统计查询报错,原报错如下。下文的现状与趋势、"
             "执行历史里记下的计划不依赖 EXPLAIN,照常给出;表统计、索引验证与代价推演这次没有。")


class PlanUnavailable(Exception):
    """按 sql_id 调优时取不到估算计划:只给现状与趋势。reason 是原报错(含已附的说明)。"""

    def __init__(self, sql_id: str, sql: str, reason: str, trend):
        super().__init__(reason)
        self.sql_id = sql_id
        self.sql = sql
        self.reason = reason
        self.trend = trend


def unavailable(runner, sql_id: str, sql: str, err: Exception) -> Exception:
    """取计划报错 err 时要抛的异常:现状与趋势取得到就降级(PlanUnavailable),一样都没有就原样返回 err。
    降级是附加的:取趋势本身出任何错也按原报错退出(原报错照样报给用户),不比修前更糟。"""
    try:
        trend = sqltrend.collect(runner, sql_id)
    except Exception:  # noqa: BLE001
        return err
    if trend.stats is None and not trend.points and not trend.history:
        return err
    return PlanUnavailable(sql_id, sql, str(err), trend)


def plan_section(exc: PlanUnavailable) -> str:
    quoted = "".join("> %s\n" % line for line in exc.reason.strip().splitlines() if line.strip())
    return "## Execution Plan\n\n%s\n\n%s\n" % (PLAN_NOTE, quoted)


def report(exc: PlanUnavailable) -> str:
    head = ("# SQL Tune — 取不到估算计划:只给现状与趋势\n\n"
            + "- SQL_ID: `%s`\n" % exc.sql_id
            + "- 原因: 取估算计划时报错,原报错见下文 Execution Plan\n"
            + "- 下一步: %s\n\n" % NEXT_STEP)
    return (head + "## SQL\n\n```sql\n%s\n```\n\n" % exc.sql.strip() + plan_section(exc)
            + sqltrendmd.report(exc.trend))


def to_json(exc: PlanUnavailable) -> dict:
    return {"sql_id": exc.sql_id, "plan_skipped": PLAN_SKIPPED, "reason": exc.reason, "next_step": NEXT_STEP,
            "original_sql": exc.sql, "trend": sqltrendmd.to_dict(exc.trend)}


def emit(exc: PlanUnavailable, fmt: str) -> int:
    """按输出格式打印,返回退出码 0(降级后的确定性结论,不是失败:现场 agent 把非零退出当可重试故障)。"""
    if fmt == "json":
        print(json.dumps(to_json(exc), ensure_ascii=False, indent=2))
    else:
        print(report(exc), end="")
    return 0


def misplaced_exit(runner, conn_name: str, sql_id: Optional[str], text: str, fmt: str) -> Optional[int]:
    """对象找不到是因为要诊断的库与取数的库不同时的出口:有 sql_id 时按 SQL 历史里的真实执行计划出分析(本行
    「部分 SQL 无法调优」);取不到就说明库不对,tune_by_id 附的 search_path / ALTER ROLE 提示在这里是误导,整段换掉。
    不是这种情形返回 None。"""
    conn = exec_db.routed(conn_name) if exec_db.object_missing(text) else None
    if conn is None:
        return None
    if sql_id is not None:
        md = history_tune.report(runner, sql_id, conn, fmt)
        if md:
            print(md, end="")
            return 0
    print("error: %s当前版本对其他库的 SQL 还不能现取计划做调优；%s" % (
        exec_db.misplaced(conn, text),
        ("这条 SQL 当时真实执行的计划可以用 gaussdb-explain --sql-id %s 看，执行统计用 gaussdb-slowsql / "
         "gaussdb-topsql 看。" % sql_id) if sql_id is not None else
        "这条 SQL 的执行统计可以用 gaussdb-slowsql / gaussdb-topsql 看。"), file=sys.stderr)
    return 1
