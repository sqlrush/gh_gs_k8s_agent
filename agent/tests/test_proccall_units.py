"""common/proccall.py:识别「只是在调用一个存储过程 / 表函数」的 SQL,交给存储过程调优(2026-11-30)。"""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from common.proccall import called_procedure  # noqa: E402


@pytest.mark.parametrize("sql,name", [
    ("select * from pckg_gram_report.proc_person_qscz_detail('2026-11', 1)", "pckg_gram_report.proc_person_qscz_detail"),
    ("SELECT * FROM gmag.pkg.f(1, 'a)b') t WHERE t.x = 1 ORDER BY 1;", "gmag.pkg.f"),
    ("select gmag.f(1)", "gmag.f"),
    ("select pkg.f(1) as r from dual", "pkg.f"),
    ("call s.p(1, 'x')", "s.p"),
    ("/* 报表 */ select * from s . f ( 1 )", "s.f"),
])
def test_a_call_of_a_user_procedure_or_table_function_is_recognised(sql, name):
    assert called_procedure(sql) == name


@pytest.mark.parametrize("sql", [
    "select * from generate_series(1, 10)",                 # 不带限定名:可能是内置函数
    "select * from pg_catalog.generate_series(1, 2)",       # 系统 schema
    "select count(*) from gmag.np_due_bill where data_source = 'test'",
    "select * from t1, s.f(1)",
    "select * from s.f(1), t2",
    "select * from s.f(1) a join t on a.id = t.id",
    "select s.f(1) + 1",
    "update s.t set a = s.f(1)",
    "",
])
def test_ordinary_queries_are_left_to_sql_tuning(sql):
    assert called_procedure(sql) is None
