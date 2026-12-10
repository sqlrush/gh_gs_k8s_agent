"""题型判断 · 贴进来的 SQL 里的日期常量不算所问时段(common/triage/candidates.historical_question)。

钉住:单引号字面量、反引号、代码块里的日期 / 时刻不让问题变成历史题;题面本身说的过去时段照旧是历史题。样例是通用值。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.triage.candidates import historical_question  # noqa: E402


def test_date_literal_inside_pasted_sql_is_not_the_asked_window():
    assert not historical_question("这条查询越来越慢：SELECT count(*) FROM public.t_demo WHERE d >= '2030-01-01'")
    assert not historical_question("帮我看下 `SELECT * FROM public.t_demo WHERE d < '2030-01-01 10:00'` 为什么慢")
    assert not historical_question("这个语句很慢\n```\nSELECT 1 FROM public.t_demo WHERE d = '2030-01-01'\n```")


def test_past_window_in_the_prose_is_still_historical():
    assert historical_question("昨天 10:00 到 10:10 库很慢，当时什么原因")
    assert historical_question("2030-01-01 那天下午很慢：SELECT 1 FROM public.t_demo WHERE d = '2030-01-02'")
