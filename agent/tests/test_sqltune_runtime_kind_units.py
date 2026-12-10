"""sqltune 运行态计划和语句类型对不上时不作分析依据;表名都带 schema 时不附 search_path / ALTER ROLE 说明(1.6.1 r2)。

1. 按 sql_id 找到会话后再调 gs_get_explain,会话可能已经在执行同一事务里的下一条语句:取回的是写语句的计划
   (Insert on …)而这条是 SELECT,或反过来。这时计划、会话、开始时刻都不用,只留一句说明;报告里不再跟
   「以运行态计划为准」。类型对得上时字段原样(正常路径输出不变)。
2. 取计划报「对象不存在」时,SQL 里的表名都已带 schema 就不附「让 DBA 设 search_path(ALTER ROLE …)」;
   降级报告的「下一步」不再让人照报错后的「补充」去改 search_path。样例是通用假数据。
"""
import pathlib
import sys
from types import SimpleNamespace

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))

import planskip  # noqa: E402
import sqltune  # noqa: E402
import tunemd  # noqa: E402
import tuneruntime  # noqa: E402

from common.grmp.errors import QueryError  # noqa: E402

SELECT_SQL = "/* q_demo */ SELECT o.id, o.amount FROM app.t_demo o WHERE o.id = $1 LIMIT 10"
INSERT_SQL = "INSERT INTO app.t_demo (id, amount) VALUES ($1, $2)"
READ_PLAN = "Limit  (cost=0.43..8.45 rows=1 width=16)\n  ->  Index Scan using t_demo_pkey on t_demo o"
WRITE_PLAN = "Insert on t_demo  (cost=0.00..0.01 rows=1 width=16)\n  ->  Result  (cost=0.00..0.01 rows=1 width=0)"
HEADED_WRITE = "Datanode Name: dn_1\n" + WRITE_PLAN
STARTED = "2026-03-01 10:00:00"


@pytest.mark.parametrize("sql, plan, want", [
    (SELECT_SQL, WRITE_PLAN, "写语句的计划(Insert on t_demo)"),
    (SELECT_SQL, HEADED_WRITE, "写语句的计划(Insert on t_demo)"),
    (INSERT_SQL, READ_PLAN, "只读语句的计划"),
    (SELECT_SQL, READ_PLAN, ""),
    (INSERT_SQL, WRITE_PLAN, ""),
    ("INSERT INTO app.t_sum SELECT id, sum(amount) FROM app.t_demo GROUP BY id",
     "Insert on t_sum\n  ->  HashAggregate\n        ->  Seq Scan on t_demo", ""),
    ("WITH x AS (SELECT 1) SELECT * FROM x", WRITE_PLAN, ""),                    # WITH 开头判断不了类型,不比
    ("SELECT * FROM app.t_demo FOR UPDATE", "LockRows\n  ->  Seq Scan on t_demo", ""),
])
def test_kind_mismatch_compares_statement_type_with_plan_nodes(sql, plan, want):
    got = tuneruntime.kind_mismatch(sql, plan)
    assert got.startswith(want) if want else got == ""


def test_fields_drop_a_plan_of_another_statement_and_keep_a_matching_one():
    bad = tuneruntime.fields(tuneruntime.RuntimeLookup(WRITE_PLAN, 4321, "", STARTED), SELECT_SQL)
    assert bad["runtime_plan"] == "" and bad["runtime_plan_pid"] == 0 and bad["runtime_query_start"] == ""
    note = bad["runtime_note"]
    assert "pid=4321" in note and "Insert on t_demo" in note and "而这条语句是 SELECT" in note
    assert "不属于本 SQL,不作分析依据" in note
    good = tuneruntime.fields(tuneruntime.RuntimeLookup(READ_PLAN, 4321, "", STARTED), SELECT_SQL)
    assert good == tuneruntime.fields(tuneruntime.RuntimeLookup(READ_PLAN, 4321, "", STARTED))
    assert good["runtime_plan"] == READ_PLAN and good["runtime_plan_pid"] == 4321
    assert good["runtime_query_start"] == STARTED


def test_runtime_section_says_not_a_basis_without_the_runtime_first_line():
    tr = SimpleNamespace(trend=None, **tuneruntime.fields(tuneruntime.RuntimeLookup(WRITE_PLAN, 4321, ""), SELECT_SQL))
    text = tunemd.runtime_section(tr)
    assert "不作分析依据" in text and "以运行态计划为准" not in text and "Insert on t_demo  (cost" not in text


def _by_id(monkeypatch, sql, lookup):
    monkeypatch.setattr(sqltune, "sql_fetch", lambda r, raw_id: SimpleNamespace(
        sql=sql, truncated=False, truncated_reason="", sql_id="123", source="statement_history", schema="app"))
    monkeypatch.setattr(sqltune, "resolve_schema", lambda r, text, schema, source: (schema, source))
    monkeypatch.setattr(sqltune.coltypes, "literal_text", lambda r, text, sid: (text, ""))
    monkeypatch.setattr(sqltune, "_tune", lambda *a, **k: sqltune.TuneResult(
        original_sql=k["original_sql"], substitution=None, evidence=None))
    monkeypatch.setattr(sqltune, "_trend_for", lambda *a, **k: None)
    monkeypatch.setattr(sqltune, "_runtime_plan_for", lambda r, sid: lookup)
    return sqltune.tune_by_id(object(), None, "123", [], False)


def test_tune_by_id_checks_the_runtime_plan_against_the_statement(monkeypatch):
    tr = _by_id(monkeypatch, SELECT_SQL, tuneruntime.RuntimeLookup(WRITE_PLAN, 4321, "", STARTED))
    assert tr.runtime_plan == "" and tr.runtime_plan_pid == 0 and "不作分析依据" in tr.runtime_note
    tr = _by_id(monkeypatch, SELECT_SQL, tuneruntime.RuntimeLookup(READ_PLAN, 4321, "", STARTED))
    assert tr.runtime_plan == READ_PLAN and tr.runtime_plan_pid == 4321 and tr.runtime_query_start == STARTED


def test_tune_by_text_checks_the_runtime_plan_too(monkeypatch):
    monkeypatch.setattr(sqltune.sqlidfind, "locate", lambda r, text, suffix: SimpleNamespace(sql_id="123"))
    monkeypatch.setattr(sqltune, "_trend_for", lambda *a, **k: None)
    monkeypatch.setattr(sqltune, "_runtime_plan_for", lambda r, sid: tuneruntime.RuntimeLookup(WRITE_PLAN, 7, ""))
    base = sqltune.TuneResult(original_sql=SELECT_SQL, substitution=None, evidence=None)
    tr = sqltune._with_found_id(object(), base, SELECT_SQL, "")
    assert tr.runtime_plan == "" and tr.runtime_plan_pid == 0 and "pid=7" in tr.runtime_note


def _missing(monkeypatch, sql):
    monkeypatch.setattr(sqltune, "sql_fetch", lambda r, raw_id: SimpleNamespace(
        sql=sql, truncated=False, truncated_reason="", sql_id="123", source="statement_history", schema="qry_user"))

    def _boom(*a, **k):
        raise QueryError('ERROR:  relation "app.t_demo" does not exist')
    monkeypatch.setattr(sqltune, "_tune", _boom)
    with pytest.raises(QueryError) as ei:                 # 没有 run 的取数器:趋势取不到,按原报错退出
        sqltune.tune_by_id(object(), None, "123", [], False)
    return str(ei.value)


def test_qualified_tables_get_no_search_path_advice(monkeypatch):
    msg = _missing(monkeypatch, "select o.id from app.t_demo o join app.t_item i on i.id = o.id")
    assert 'relation "app.t_demo" does not exist' in msg and "ALTER ROLE" not in msg and "search_path" not in msg


def test_an_unqualified_table_still_gets_the_search_path_advice(monkeypatch):
    msg = _missing(monkeypatch, "select o.id from app.t_demo o join t_item i on i.id = o.id")
    assert "这条 SQL 的执行 schema 是 qry_user" in msg and "ALTER ROLE" in msg


def test_degraded_next_step_does_not_steer_to_the_search_path_advice():
    assert "按 Execution Plan 一节原报错里的提示处理" not in planskip.NEXT_STEP
    assert "不要直接照着改 search_path" in planskip.NEXT_STEP and "gaussdb-explain `--sql-id`" in planskip.NEXT_STEP
