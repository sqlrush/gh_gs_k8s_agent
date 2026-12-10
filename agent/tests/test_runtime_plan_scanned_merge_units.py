"""首诊长语句的对象按运行态计划补表(common/triage/runtime_plan.with_scanned_tables)。

长语句的文本只截了前一段、FROM 落在截断之后时,对象里只有会话号和语句号;证据门按对象把根因(表)与证据关联,
这条长语句就成了「另一个对象的记录」,首诊给的默认判断原样提交也被退回。钉住:
- 同一会话运行态计划扫描节点读的表并进长语句(和计划本身)的对象;
- 计划里是裸表名、本次首诊里带模式的全名只有一个对得上时补全名;对不上、有两个时只记裸表名,不猜模式;
- 截断在标识符中间留下的残名(是计划里某张表名的前缀、本身又不是计划里的表)不再作对象;
- 没有运行态计划的会话原样;截出了真表名的照旧保留。
样例是手工构造的,取值与任何回放场景无关。
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from common.triage import runtime_plan as rp  # noqa: E402

HEAD = "会话 pid=%s 此刻的运行态计划（gs_get_explain 取内核里正在执行的计划，未执行该语句；行数为估算）："


def _plan(pid, sql, objects, scans):
    body = " ".join("->  Seq Scan on %s x (rows=1 width=8)" % t for t in scans)
    return {"source": rp.PLAN_SOURCE, "metric": rp.PLAN_METRIC, "objects": (pid, sql, *objects),
            "summary": HEAD % pid + "Aggregate (rows=1 width=8) " + body}


def _sql(pid, sql, *tables):
    return {"metric": "long_running_sql", "objects": (pid, sql, *tables), "summary": "会话 pid=%s 的语句 %s" % (pid, sql)}


FULL = _sql("801", "61", "app.t_ledger", "t_ledger", "app.t_item", "t_item")
CUT = _sql("802", "62")                                    # 语句截在 FROM 之前
STUB = _sql("803", "63", "app.t_ledger", "t_ledger", "app.t", "t")   # 末尾截出了残名 app.t


def test_cut_statement_gets_the_tables_its_plan_scans_with_the_unique_full_name():
    plans = (_plan("801", "61", FULL["objects"][2:], ["t_ledger", "t_item"]),
             _plan("802", "62", ("t_ledger",), ["t_ledger"]))
    running, merged_plans = rp.with_scanned_tables((FULL, CUT), plans)
    assert running[0]["objects"] == FULL["objects"], "截出了真表名的照旧"
    assert running[1]["objects"] == ("802", "62", "app.t_ledger", "t_ledger")
    assert merged_plans[1]["objects"] == ("802", "62", "t_ledger", "app.t_ledger"), "计划本身也补全名"


def test_truncated_tail_identifier_is_dropped_when_the_plan_shows_the_real_table():
    plans = (_plan("803", "63", ("app.t_ledger", "t_ledger", "app.t", "t", "t_item"), ["t_ledger", "t_item"]),)
    running, merged_plans = rp.with_scanned_tables((FULL, STUB), plans)
    assert running[1]["objects"] == ("803", "63", "app.t_ledger", "t_ledger", "app.t_item", "t_item")
    assert "app.t" not in merged_plans[0]["objects"] and "t" not in merged_plans[0]["objects"]


def test_bare_name_stays_bare_when_no_or_several_full_names_match():
    other = _sql("804", "64", "rpt.t_ledger", "t_ledger")
    plans = (_plan("802", "62", (), ["t_ledger", "t_misc"]),)
    running, _ = rp.with_scanned_tables((FULL, other, CUT), plans)
    assert running[2]["objects"] == ("802", "62", "t_ledger", "t_misc"), "两个模式都有同名表、一个都没有:不猜模式"


def test_sessions_without_a_plan_are_unchanged():
    assert rp.with_scanned_tables((CUT,), ()) == ((CUT,), ())
    running, _ = rp.with_scanned_tables((FULL, CUT), (_plan("801", "61", FULL["objects"][2:], ["t_ledger"]),))
    assert running[1] is CUT
