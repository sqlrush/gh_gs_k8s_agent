"""v1.7.3 rc6 归因后的通用修复:过程调用会话的下一步、循环内吞异常、现象下一步填实名、Top SQL 浮点取整、
通用计划偏斜的读数前置。名称与读数都是合成输入。"""
import pathlib
import sys
from types import SimpleNamespace

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-memanalyze" / "scripts"))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-procinfo" / "scripts"))

import procanalyze as pa  # noqa: E402
import sessrun  # noqa: E402
from common.skillrecord import topsql as rec_topsql  # noqa: E402
from common.skillrecord.base import TEXT_MAX, truncate  # noqa: E402
from common.triage import phenomena  # noqa: E402

LOOP_BODY = """DECLARE v_fail int := 0;
BEGIN
  FOR r IN SELECT id FROM t LOOP
    BEGIN
      UPDATE t SET x = 1 WHERE id = r.id;
    EXCEPTION
      WHEN OTHERS THEN
        v_fail := v_fail + 1;
    END;
  END LOOP;
  LOOP
    BEGIN
      PERFORM 1;
    EXCEPTION WHEN OTHERS THEN
      RAISE;
    END;
  END LOOP;
END"""


def test_procedure_call_session_next_step_points_to_proc_body():
    info = {"pid": "41", "state": "active", "query": "call app.p_run(1, 2)"}
    step = sessrun.next_step(info)
    assert "gaussdb-procinfo app.p_run" in step and "gaussdb-explain" not in step
    plain = sessrun.next_step(dict(info, query="select * from t where a = 1"))
    assert "gaussdb-explain" in plain and "--pid 41" in plain


def test_swallowed_exception_in_loop_is_reported_with_the_branch_statement():
    found = [f for f in pa.scan_structure(LOOP_BODY) if f.kind == pa.SWALLOWED]
    assert len(found) == 1                                   # 带 RAISE 的分支不算
    assert found[0].line == 7 and found[0].snippet == "WHEN OTHERS THEN v_fail := v_fail + 1;"
    assert any(f.kind == "exception_in_loop" for f in pa.scan_structure(LOOP_BODY))


def test_swallowed_outside_loop_is_not_reported():
    body = "BEGIN\n  UPDATE t SET x = 1;\nEXCEPTION\n  WHEN OTHERS THEN\n    NULL;\nEND"
    assert not [f for f in pa.scan_structure(body) if f.kind == pa.SWALLOWED]


def test_phenomenon_next_steps_name_the_procedure_and_function_from_readings():
    items = [SimpleNamespace(summary="会话 1 的 call_sec = 5（语句=call app.p_run(1)，应用=JobWorker）"),
             SimpleNamespace(summary="计划风险：1 的 condition_udf = Filter: ((x)::text = (app.f_cut(1, '|'::text, 2))::text)")]
    lines = phenomena.next_step_lines(phenomena.evidence_terms(items), items)
    text = "\n".join(lines)
    assert "gaussdb-procinfo app.p_run" in text and "gaussdb-procinfo app.f_cut" in text
    assert "<模式." not in text
    assert "<模式.过程>" in "\n".join(phenomena.next_step_lines(("定时作业",)))      # 认不出时保持占位


def test_topsql_float_readings_are_rounded_for_reading():
    assert rec_topsql.shown(6.650000078194749) == 6.65 and rec_topsql.shown(2.419999992948824) == 2.42
    assert rec_topsql.shown(0.0066000000001682135) == 0.0066 and rec_topsql.shown(42739443) == 42739443
    assert rec_topsql.shown("x") == "x"


def test_generic_skew_detail_keeps_key_readings_within_the_summary_cut():
    sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))
    import genericskew
    stat = SimpleNamespace(table="app.t_a", column="grp", mcv=["HOT"], mcv_freqs=[0.712])
    f = genericskew._finding("t_a.grp", "$1", stat, 38640.0, 1 / 18.0, 0.712)
    cut = truncate(f.detail, TEXT_MAX)
    assert "通用计划" in cut and "2147" in cut and "27512" in cut and "71.2%" in cut
    assert truncate(f.advice, TEXT_MAX).find("use_cplan") >= 0 and "force_custom_plan" in f.advice


def test_relative_start_until_now_for_instance_resource_questions():
    import datetime as dt
    from common.triage import reltime
    now = dt.datetime(2030, 3, 4, 10, 10, 45)
    assert reltime.since_window("从今天早上上班起，数据库 CPU 一直在 85% 以上", now) == ("2030-03-04 08:00:00",
                                                                                       "2030-03-04 10:10:45")
    assert reltime.since_window("从昨晚起负载一直很高", now)[0] == "2030-03-03 18:00:00"
    assert reltime.since_window("从今天上午 9:30 开始 IO 很高", now)[0] == "2030-03-04 09:30:00"
    assert reltime.since_window("从晚上开始 CPU 高", dt.datetime(2030, 3, 4, 2, 0))[0] == "2030-03-03 18:00:00"


def test_relative_start_is_not_taken_for_other_questions():
    import datetime as dt
    from common.triage import reltime
    now = dt.datetime(2030, 3, 4, 10, 10, 45)
    for q in ("从今天早上开始，几个存储过程一直报错退出",          # 不是资源曲线
              "接口从今天上午开始变得很慢",                        # 单条语句变慢照旧问此刻
              "从昨晚上线后开始 CPU 高",                           # 变更时刻
              "从早上开始 CPU 高，十点后恢复了",                   # 已恢复:终点不是此刻
              "今天下午 3 点开始 CPU 高",                          # 起点晚于此刻
              "一刻钟前开始 CPU 高"):                              # 「N 前」交给 ago_window
        assert reltime.since_window(q, now) == ("", ""), q


def test_relative_window_uses_the_relative_start():
    import datetime as dt
    from common.triage import assessment
    now = dt.datetime(2030, 3, 4, 10, 10, 45, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    got = assessment.relative_window("从今天早上上班起，数据库 CPU 就一直在 85% 到 90% 之间，昨天同一时间才五十出头",
                                     "Asia/Shanghai", now)
    assert got == ("2030-03-04 08:00:00", "2030-03-04 10:10:45")


def test_session_by_pid_keeps_the_statement_id_and_record_names_it():
    from common import kernel_funcs as kf
    from common.skillrecord import explain as rec_explain
    rows = [{"pid": 7, "unique_sql_id": 123456, "query": "select 1", "query_start": "2030-03-04 10:00:00"}]
    assert kf._session_from(rows).sql_id == "123456"
    assert kf._session_from([dict(rows[0], unique_sql_id=0)]).sql_id == ""
    session = {"pid": 7, "sql_id": "123456", "query_start": "2030-03-04 10:00:00"}
    assert rec_explain.subject("gs_get_explain 运行态计划(pid=7)", session) == ["123456", "会话 7"]
    assert rec_explain.subject("sql_id=99 的计划", session) == ["99", "会话 7"]      # 来源写了 sql_id 时以来源为准
    assert rec_explain.subject("gs_get_explain 运行态计划(pid=7)", {"pid": 7}) == ["会话 7"]


def test_plan_change_plans_give_misestimate_readings():
    from common import skillrecord
    after = """Nested Loop  (cost=1.00..900.00 rows=2147 width=8) (actual time=0.1..9000.0 rows=27512 loops=1)
  ->  Seq Scan on app.t_a a  (cost=0.00..500.00 rows=2147 width=8) (actual time=0.1..20.0 rows=27512 loops=1)
        Filter: ((grp)::text = $1)
  ->  Index Scan using t_b_pk on app.t_b b  (cost=0.43..0.50 rows=1 width=8) (actual time=0.3..0.3 rows=1 loops=27512)"""
    payload = {"sql_id": "321", "original_sql": "select * from app.t_a a join app.t_b b on a.id = b.id where a.grp = $1",
               "plan_skipped": "写语句不取计划", "reason": "写语句不取计划",
               "trend": {"changes": [{"hour": "2030-03-04 02:00", "before_hour": "2030-03-03 23:00",
                                      "before_plan": "", "after_plan": after}]}}
    items = skillrecord.convert("gaussdb-sqltune", payload)
    mis = [i for i in items if i["category"].startswith("计划变化（变化后") and "app.t_a" in i["objects"]]
    assert mis and "321" in mis[0]["objects"] and mis[0]["ts"]
    assert "估算 2147 行、实际 27512 行" in mis[0]["summary"] and "低估" in mis[0]["summary"]
    assert "通用计划" in mis[0]["summary"]                     # 语句带 $n:低估时提示通用计划


# ---------------------------------------------------------------- 按语句归并的读数:回执是标准的「维：对象 的 列 = N」

def test_grouped_idle_row_summary_is_the_standard_receipt_form():
    from common import skillrecord
    stmt = "UPDATE s.t_a SET k = $1 WHERE id = $2"
    dim = {"dimension": "Idle-in-Transaction by Statement", "headline": "事务中空闲会话共 9 个，按语句归并 1 类",
           "headers": ["语句", "会话数", "最长空闲(s)", "用户", "最早一条事务开始于", "最近一条事务开始于", "近10分钟新开"],
           "rows": [[stmt, "9", "300", "u1", "8 分钟前", "20 秒前", "9"]]}
    payload = {"checked_at": "2026-12-01 10:00:00", "dims": [dim], "findings": []}
    items = skillrecord.convert("gaussdb-health", payload, dims=[dim["dimension"]])
    count = next(i for i in items if i["metric"] == "会话数")
    assert "Idle-in-Transaction by Statement：%s 的 会话数 = 9（最长空闲(s)=300，" % stmt in count["summary"]
    assert count["value"] == "9" and count["objects"] == [stmt]
    idle = next(i for i in items if i["metric"] == "最长空闲(s)")
    assert "%s 的 最长空闲(s) = 300" % stmt in idle["summary"]


def test_grouped_idle_headline_is_read_in_both_the_new_and_the_earlier_wording():
    from common.triage import idle_txn
    new = SimpleNamespace(value="事务中空闲会话共 12 个，按语句归并 2 类：`UPDATE t SET a = ?` 这类会话有 10 个"
                                "（最长空闲 30 秒，近 10 分钟还新开 6 个）；`select 1` 这类会话有 2 个（最长空闲 9 秒）")
    old = SimpleNamespace(value="事务中空闲会话共 12 个，按语句归并 2 类：UPDATE t SET a = ? × 10"
                                "（最长空闲 30 秒，近 10 分钟还新开 6 个）；select 1 × 2（最长空闲 9 秒）")
    want = [("UPDATE t SET a = ?", 10, 6), ("select 1", 2, 0)]
    assert idle_txn.head_groups(new) == want and idle_txn.head_groups(old) == want
