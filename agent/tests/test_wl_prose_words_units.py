"""白名单检索:「要什么」里当普通英文用的概念词不按列反查视图(common/wl/match.py PROSE_WORDS,v1.7.3 rc5)。

statement、transaction、vacuum、tablespace、page 这类词碰巧是个别视图的列名(pg_cursors.statement、
pg_prepared_xacts.transaction……),原先被当成「要什么」点名的列,按列字典反查出无关视图加配,还给一句误导的列提示。
真正的列名(datconnlimit、rolconnlimit 这类)照旧反查加配;点名了数据来源时这些词照旧可以当那个来源的列。
"""
import pytest

from common.wl import match, sqlparse, syscols
from test_wl_rc7_units import LIMIT_DRAFT, LIMIT_NEED  # noqa: E402

DRAFT = sqlparse.parse("SELECT pid, state, query, xact_start FROM pg_stat_activity WHERE state = 'idle in transaction'")


@pytest.mark.parametrize("word", ["statement", "transaction", "vacuum", "tablespace", "page"])
def test_prose_word_is_not_looked_up_as_a_column(word):
    if not syscols.load().distinct(word):
        pytest.skip("列字典里 %s 不算专门列名,本来就不反查" % word)
    need = "事务中空闲会话按 %s 归并的个数和最长空闲时长" % word
    drafts, notes = match.need_column_drafts(DRAFT, need)
    assert drafts == [] and notes == []


def test_real_column_names_are_still_looked_up():
    res_notes = match.need_column_drafts(sqlparse.parse(LIMIT_DRAFT), LIMIT_NEED)[1]
    assert any("datconnlimit" in n for n in res_notes)


def test_need_without_sources_does_not_build_a_draft_from_a_prose_word():
    assert match.need_draft("按 statement 归并事务中空闲的会话个数", []) is None


def test_lookup_columns_keeps_identifiers():
    assert match.lookup_columns(("statement", "confl_snapshot", "datconnlimit", "Query")) == ("confl_snapshot",
                                                                                               "datconnlimit")
