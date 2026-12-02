"""执行计划是什么性质的 —— 各技能输出执行计划时在计划上方写一行(2026-12-01 v1.5.6,Harbor E04)。

Harbor E04(事后内存分析):memanalyze 标的是「推断」,模型另跑 gaussdb-explain 拿到一棵计划,输出头只写
「来源:EXPLAIN 模板(explain.plan_text)」,模型没看懂这是**现在**对这条 SQL 做的估算,在回答里写成「实际执行计划是
Hash Join」,把推断说成了实测。所以计划的性质不靠读者从来源里推,直接写成一句人话:

  estimate_now    现在做的 EXPLAIN(不执行):估算计划,不是当时实际执行的计划
  actual_now      现在 EXPLAIN ANALYZE 真执行了一次:实际计划,但不是当时那次执行
  actual_history  SQL 执行历史(statement_history.query_plan)里记下的:当时实际执行的计划
  runtime_now     内核运行态计划(gs_get_explain):该会话此刻正在执行的计划

explain、sqltune、proctune、WDR 的附录都用这里的写法,JSON 里给 plan_kind(机器读)与 plan_kind_text(这句话)。
"""
from __future__ import annotations

ESTIMATE_NOW = "estimate_now"
ACTUAL_NOW = "actual_now"
ACTUAL_HISTORY = "actual_history"
RUNTIME_NOW = "runtime_now"

TEXT = {
    ESTIMATE_NOW: "这是现在对这条 SQL 做的估算计划（EXPLAIN，没有执行），不是当时实际执行的计划",
    ACTUAL_NOW: "这是现在把这条 SQL 实际执行一次得到的计划（EXPLAIN ANALYZE），不是当时那次执行的计划",
    ACTUAL_HISTORY: "这是当时实际执行的计划（取自 SQL 执行历史）",
    RUNTIME_NOW: "这是该会话此刻正在执行的计划（内核运行态计划），不是过去某次执行的计划",
}


def of_explain(analyzed: bool) -> str:
    """现在做的 EXPLAIN:真 ANALYZE 了是 actual_now,否则(含要了 ANALYZE 却没生效)是 estimate_now。"""
    return ACTUAL_NOW if analyzed else ESTIMATE_NOW


def line(kind: str) -> str:
    """计划上方那一行(markdown 引用块)。认不得的 kind 返回空串。"""
    text = TEXT.get(kind, "")
    return "> 计划性质：%s。\n" % text if text else ""


def fields(kind: str) -> dict:
    """JSON 里追加的两个字段(只增不减)。"""
    return {"plan_kind": kind, "plan_kind_text": TEXT.get(kind, "")}
