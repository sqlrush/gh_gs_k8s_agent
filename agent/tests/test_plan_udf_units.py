"""v1.7.3 rc5:执行计划条件里调用的自定义函数(common/plan_udf)与 sqltune 的确定性发现。名称都是合成输入。

没声明易变性的函数按 VOLATILE 逐行求值,函数体跟着按行执行;只看计划常常注意不到条件右边是个函数。
系统模式与内置包里的函数不算;只在条件行里认,投影列里的函数不算。
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))

import evidence as sqltune_evidence  # noqa: E402
from common import plan_udf  # noqa: E402

PLAN = """Limit  (cost=30.12..30.13 rows=1 width=148)
  ->  Sort  (cost=30.12..30.13 rows=1 width=148)
        Sort Key: pub_time DESC
        ->  Index Scan using idx_box_cust_time on t_box n  (cost=0.57..30.11 rows=1 width=148)
              Index Cond: (((n.cust_id)::text = '1001'::text) AND (n.pub_time >= '2030-01-01'::timestamp))
              Filter: ((n.cat)::text = (app.f_split_part($3, '|'::character varying, 2))::text)"""


def test_condition_calls_finds_udf_in_filter():
    assert plan_udf.condition_calls(PLAN) == [("app.f_split_part", PLAN.splitlines()[-1].strip())]


@pytest.mark.parametrize("line", [
    "Filter: (pg_catalog.lower((name)::text) = 'a'::text)",
    "Filter: (dbe_lob.getlength(doc) > 0)",
    "Index Cond: (n.cust_id = '1001'::text)",
    "Output: app.f_split_part(n.cat, '|', 1)",          # 投影列,不是条件
    "Filter: (upper((name)::text) = 'A'::text)",         # 没带模式名的按内置函数看
])
def test_not_a_condition_udf(line):
    assert plan_udf.condition_calls(line) == []


def test_sqltune_reports_condition_udf_with_next_step():
    found = [f for f in sqltune_evidence.scan_plan(PLAN) if f.kind == "condition_udf"]
    assert len(found) == 1 and found[0].severity == "warn"
    assert "app.f_split_part" in found[0].detail
    assert "VOLATILE" in found[0].advice and "gaussdb-procinfo app.f_split_part" in found[0].advice
    assert "enable_immutable_optimization" not in found[0].advice


def test_summary_text_matches_requery_phenomenon():
    """台账摘要是计划条件行原文(record 转写 sqltune 的发现),按实测补查认得出这个现象。"""
    assert plan_udf.IN_CONDITION.search("Filter: ((n.cat)::text = (app.f_split_part($3, '|', 2))::text)（建议：…）")
