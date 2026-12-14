"""运行态计划:按 sql_id 找正在执行的会话,取它此刻实际在走的计划(gs_get_explain)。原在 sqltune.py,1.6.2 挪出。

返回值仍是 (plan, pid, note) 三元组(老调用按三元组解包、比较,单测按三元组替身),另带 query_start 属性:
找活跃会话的 explain.active_pid 本来就取回了它,sqlinflight 算「此刻这一次已运行多久」直接用,不再多调一次。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re

import common
from common import access
from common import kernel_funcs as kf
from common.grmp import statement as stmt_mod


class RuntimeLookup(tuple):
    """(plan, pid, note) 三元组,另带 query_start(会话当前语句的开始时刻;没找到会话时空串)。"""

    def __new__(cls, plan: str, pid: int, note: str, query_start: str = ""):
        obj = super().__new__(cls, (plan, pid, note))
        obj.query_start = str(query_start or "")
        return obj


# 运行态计划依赖的白名单脚本(走中间件必须先注册;交付闸按脚本名全串在 skills/ 里检索,故写全):
#   explain.kernel_funcs / explain.active_pid / explain.runtime_plan
def runtime_plan_for(runner, sql_id) -> RuntimeLookup:
    """(plan, pid, note)。尽力而为:任何失败都只落到 note,不影响调优主流程。

    gs_get_explain 只能看**正在执行**的语句,所以先按 unique_sql_id 在 pg_stat_activity 找活跃会话;
    找不到是常态(SQL 早跑完了),说明一句即可。函数在但返回为空按文档前提说明(track_activities /
    plan_collect_thresh)。openGauss 没有这个函数,不说「该有而没有」。
    """
    probe = kf.probe(runner)
    if not probe.has_explain:
        return RuntimeLookup("", 0, kf.missing_note(probe))
    try:
        sess = kf.active_session_for_sql(runner, sql_id)
    except (access.QueryError, common.DBError, ValueError) as exc:
        return RuntimeLookup("", 0, f"定位正在执行该 SQL 的会话失败:{exc}")
    if sess is None:
        return RuntimeLookup("", 0, ("该 SQL 当前没有正在执行的会话,未取运行态计划——gs_get_explain 只能看正在执行的语句;"
                                     "上面的 EXPLAIN 估算计划仍然有效。"))
    started = getattr(sess, "query_start", "")
    try:
        return RuntimeLookup(kf.runtime_plan(runner, sess.pid, probe.explain_args), sess.pid, "", started)
    except kf.NoRuntimePlan as exc:
        return RuntimeLookup("", sess.pid, str(exc), started)
    except (access.QueryError, common.DBError) as exc:
        return RuntimeLookup("", sess.pid, f"gs_get_explain 调用失败:{exc}", started)


_WRITE_KEYWORDS = ("insert", "update", "delete", "merge")
_WRITE_NODE_RE = re.compile(r"^\s*(?:->\s*)?((?:Vector\s+)?(?:Insert|Update|Delete|Merge)\s+on\s+\S+)", re.M)
KIND_NOTE = ("会话 pid=%s 取回的运行态计划是%s,而这条语句是 %s:按 sql_id 找到会话之后、取计划之前,"
             "它已经在执行别的语句。这份计划不属于本 SQL,不作分析依据;分析以上面的估算计划与 Plan Changes 为准。")


def kind_mismatch(sql: str, plan: str) -> str:
    """语句类型和运行态计划对不上时返回计划那一侧的说法,对得上或判断不了时返回空串。
    只比 SELECT 与 INSERT / UPDATE / DELETE / MERGE:只读语句的计划里不会有写节点(Insert on … 等),写语句的一定有;
    WITH 等开头判断不了类型的不比。gs_get_explain 看的是会话「此刻」的语句,可能已是同一事务里的下一条(1.6.2)。"""
    keyword, node = stmt_mod.leading_keyword(sql), _WRITE_NODE_RE.search(plan or "")
    if keyword == "select" and node:
        return "写语句的计划(%s)" % node.group(1)
    if keyword in _WRITE_KEYWORDS and (plan or "").strip() and not node:
        return "只读语句的计划(没有 Insert / Update / Delete / Merge on 节点)"
    return ""


def fields(lookup, sql: str = "") -> dict:
    """TuneResult 的四个运行态字段;替身给的是普通三元组时 query_start 为空串。
    给了 sql 且运行态计划和它的语句类型对不上时:计划、会话与开始时刻都不用(那个会话已不在执行这条语句),只留说明。"""
    plan, pid, note = lookup
    other = kind_mismatch(sql, plan) if sql and plan else ""
    if other:
        return dict(runtime_plan="", runtime_plan_pid=0, runtime_query_start="",
                    runtime_note=KIND_NOTE % (pid, other, stmt_mod.leading_keyword(sql).upper()))
    return dict(runtime_plan=plan, runtime_plan_pid=pid, runtime_note=note,
                runtime_query_start=getattr(lookup, "query_start", ""))


__all__ = ["KIND_NOTE", "RuntimeLookup", "fields", "kind_mismatch", "runtime_plan_for"]
