"""v1.7.3:计划条件里调用的自定义函数记成台账读数(common/skillrecord/udfcond)。名称都是合成输入。

易变性只按计划读数判断:索引条件里的函数不是 VOLATILE;参数全是常量仍留在过滤条件里的不是 IMMUTABLE;
其余记「未取到」。每次执行调用次数只在实际执行过的计划里推算,条件里还有别的条件时记上限。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import skillrecord  # noqa: E402
from common.skillrecord import udfcond  # noqa: E402
from common.skillrecord.base import Scope  # noqa: E402

EST = """Limit  (cost=30.12..30.13 rows=1 width=148)
  ->  Sort  (cost=30.12..30.13 rows=1 width=148)
        Sort Key: pub_time DESC
        ->  Index Scan using idx_box_cust_time on app.t_box n  (cost=0.57..30.11 rows=1 width=148)
              Index Cond: (((n.cust_id)::text = '1001'::text) AND (n.pub_time >= '2030-01-01'::timestamp))
              Filter: ((n.cat)::text = (app.f_split_part(1, '|'::character varying, 2))::text)"""
ANALYZED = """Limit  (cost=30.12..30.13 rows=1 width=148) (actual time=3.100..3.200 rows=20 loops=1)
  ->  Index Scan using idx_box on app.t_box n  (cost=0.57..30.11 rows=1 width=148) (actual time=0.1..3.0 rows=20 loops=2)
        Index Cond: ((n.cust_id)::text = '1001'::text)
        Filter: ((n.cat)::text = (app.f_split_part(1, '|'::character varying, 2))::text)
        Rows Removed by Filter: 300"""
NOW = Scope("此刻（现做的 EXPLAIN 估算，未执行）")


def _by_metric(items):
    return {i["metric"]: i for i in items}


def test_constant_args_still_called_in_filter_is_not_immutable():
    got = _by_metric(udfcond.items(EST, ["123"], NOW, "gaussdb-sqltune"))
    vol = got[udfcond.VOLATILITY_METRIC]
    assert vol["value"] == udfcond.NOT_IMMUTABLE and "默认 volatile" in vol["value"]
    assert vol["objects"] == ["app.f_split_part", "123"] and vol["category"] == udfcond.CATEGORY
    assert "折叠成常量" in vol["summary"] and "每一行" in vol["summary"]
    assert udfcond.CALLS_METRIC not in got and udfcond.CALLS_CAP_METRIC not in got      # 估算计划不推算次数


def test_bind_parameter_args_give_no_volatility_claim():
    got = _by_metric(udfcond.items(EST.replace("f_split_part(1,", "f_split_part($3,"), [], NOW, "x"))
    vol = got[udfcond.VOLATILITY_METRIC]
    assert vol["value"] == udfcond.UNKNOWN and "provolatile" in vol["summary"]


def test_function_in_index_condition_is_not_volatile():
    plan = "Index Scan using k on app.t  (cost=1.00..2.00 rows=1 width=4)\n  Index Cond: (t.k = app.f_key(n.a))"
    vol = _by_metric(udfcond.items(plan, [], NOW, "x"))[udfcond.VOLATILITY_METRIC]
    assert vol["value"] == udfcond.NOT_VOLATILE and vol["objects"] == ["app.f_key"]


def test_calls_per_execution_from_analyzed_plan():
    calls = _by_metric(udfcond.items(ANALYZED, ["123"], NOW, "x"))[udfcond.CALLS_METRIC]
    assert calls["value"] == (20 + 300) * 2
    assert "过滤掉的行数 300" in calls["summary"] and "loops 2" in calls["summary"]


def test_calls_with_other_conjuncts_are_a_cap():
    plan = ANALYZED.replace("Filter: ((n.cat)", "Filter: ((n.flag = 1) AND (n.cat)")
    got = _by_metric(udfcond.items(plan, [], NOW, "x"))
    assert got[udfcond.CALLS_CAP_METRIC]["value"] == 640 and "上限" in got[udfcond.CALLS_CAP_METRIC]["summary"]
    assert udfcond.CALLS_METRIC not in got


def test_constant_arg_forms():
    line = ("Filter: (x = app.f((-1), 'a''b'::text, NULL, '2020-01-01'::timestamp without time zone, "
            "1.5::numeric(10,2)))")
    assert udfcond.constant_args(line, "app.f")
    assert not udfcond.constant_args("Filter: (x = app.f(n.a, 1))", "app.f")
    assert not udfcond.constant_args("Filter: (x = app.f($1))", "app.f")


def test_system_functions_and_plain_plans_give_nothing():
    assert udfcond.items("Seq Scan on t  (cost=0.00..1.00 rows=1 width=4)\n  Filter: (lower(name) = 'a'::text)",
                         [], NOW, "x") == []
    assert udfcond.items("", [], NOW, "x") == []


def test_sqltune_and_explain_records_carry_the_readings():
    tuned = {"sql_id": "123", "source": "now", "evidence": {"plan": EST, "analyzed": False, "findings": [],
                                                              "tables": []}}
    metrics = [i["metric"] for i in skillrecord.convert("gaussdb-sqltune", tuned)]
    assert udfcond.VOLATILITY_METRIC in metrics
    explained = {"plan": ANALYZED, "source": "sql_id=123", "analyzed": True, "findings": []}
    metrics = [i["metric"] for i in skillrecord.convert("gaussdb-explain", explained)]
    assert udfcond.VOLATILITY_METRIC in metrics and udfcond.CALLS_METRIC in metrics
