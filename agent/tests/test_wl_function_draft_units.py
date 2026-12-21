"""白名单检索 · 只调函数的草稿与按申请登记条目的提示(common/wl/matchfuncs.py、match.py、matchcols.py,v1.7.3 rc5)。

草稿没有数据来源、只调用取数函数(SELECT f(…))时,原先只按关键词打分;为同一缺口拟过申请、由人工登记的条目名字里
没有「要什么」的词,得分低于门槛就列不出来,再次诊断时又去重新申请。钉住:
  1. 条目正文调用了草稿的取数函数:算覆盖(超集可用,结果本地再筛),排在只按关键词配上的条目前面;
  2. 只调通用函数(now、count 这类)的草稿不算;没调用同样函数的条目得分与原先(只按关键词)相同;
  3. 只调了一部分:部分覆盖,缺的写「函数 X」;
  4. 排在最前的登记条目部分覆盖、缺的列它正文里都用到了(关联或算出判读列):也提示先执行它、看判读列够不够;
     缺的列它没用到的不提示。
SQL、名字都是合成输入。
"""
import pathlib
import sys

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT / "tests"))

from common.grmp.client import Operation  # noqa: E402
from common.wl import catalog as cat  # noqa: E402
from common.wl import match, matchcols, matchfuncs, propose, settings, sqlparse  # noqa: E402

SIZES = "SELECT datname, pg_database_size(datname) AS bytes FROM pg_database ORDER BY 2 DESC LIMIT 50"
STATS = "SELECT datname, numbackends, xact_commit FROM pg_stat_database LIMIT 50"
DRAFT = "SELECT pg_database_size('appdb')"
NEED = "业务库 appdb 现在占了多大空间"


def _registered(sql):
    return cat.proposed_script_name(propose.slug_of(sqlparse.parse(sql)), sqlparse.fingerprint(sql))


def _cat(*ops):
    return cat.build([Operation(i, n, "SQL", body) for i, n, body in ops], settings.load({}), local={}, owners={})


def test_function_draft_finds_the_entry_calling_the_same_function():
    name = _registered(SIZES)
    entries = _cat(("9001", "查看数据库统计", STATS), ("9002", name, SIZES)).entries
    res = match.search_full(entries, NEED, DRAFT)
    first = res.candidates[0]
    assert first.entry.id == "9002" and first.verdict == match.SUPERSET and first.covered
    assert first.score >= matchfuncs.FUNC_WEIGHT + matchfuncs.FUNC_BASE
    assert first.reason == match.FUNCTION_REASON % "pg_database_size" and first.local_sql_hint == "SELECT * FROM t"
    assert match.proposed_note(res.candidates) == match.PROPOSED_NOTE % "9002"


def test_generic_functions_do_not_make_a_function_draft():
    assert not matchfuncs.function_draft(sqlparse.parse("SELECT now(), current_database()"))
    assert not matchfuncs.function_draft(sqlparse.parse("SELECT count(*) FROM pg_class"))     # 有数据来源:照原样比
    assert matchfuncs.data_functions(sqlparse.parse("SELECT pg_size_pretty(pg_database_size('x'))")) == (
        "pg_database_size",)


def test_entries_without_the_function_keep_the_keyword_score():
    entry = _cat(("9001", "查看数据库统计", STATS)).entries[0]
    by_function = match.judge_entry(entry, NEED, sqlparse.parse(DRAFT), "")
    by_keyword = match.judge_entry(entry, NEED, None, "")
    assert (by_function.score, by_function.verdict, by_function.reason) == (
        by_keyword.score, by_keyword.verdict, by_keyword.reason)


def test_partly_called_functions_are_partial():
    entry = _cat(("9002", _registered(SIZES), SIZES)).entries[0]
    c = match.judge_entry(entry, NEED, sqlparse.parse("SELECT pg_database_size('a'), pg_tablespace_size('b')"), "")
    assert c.verdict == match.PARTIAL and c.missing == ("函数 pg_tablespace_size",) and not c.covered


def test_alternatives_keep_a_function_draft():
    draft = sqlparse.parse(DRAFT)
    assert matchcols.alternatives(draft, False)[1] == [draft]
    assert matchcols.alternatives(sqlparse.parse("SELECT now()"), False)[1] == [None]


PAGES = "SELECT c.relname, (c.relpages > 1000) AS is_big FROM pg_class c WHERE c.relkind = 'r' LIMIT 100"


# 缺的列只在条目的 WHERE 里用到(没有输出、也没算出输出列):仍是部分覆盖,给较软的一句
PAGES_WHERE = "SELECT c.relname, c.relkind FROM pg_class c WHERE c.relpages > 1000 LIMIT 100"


def test_registered_partial_entry_using_the_missing_columns_gets_a_softer_note():
    entries = _cat(("9003", _registered(PAGES_WHERE), PAGES_WHERE)).entries
    res = match.search_full(entries, "哪些表占的页数多", "SELECT relname, relpages FROM pg_class")
    top = res.candidates[0]
    assert top.verdict == match.PARTIAL and match.derived_columns(top) == ("relpages",)
    assert match.proposed_note(res.candidates) == match.PROPOSED_DERIVED_NOTE % ("9003", "relpages")


def test_registered_entry_computing_an_output_from_the_column_covers_it():
    """v1.7.3 rc6:输出项 (c.relpages > 1000) AS is_big 由 relpages 算出,按正文认作覆盖 relpages,下一步叫先执行它。"""
    entries = _cat(("9003", _registered(PAGES), PAGES)).entries
    res = match.search_full(entries, "哪些表占的页数多", "SELECT relname, relpages FROM pg_class")
    top = res.candidates[0]
    assert top.covered and top.verdict in (match.DIRECT, match.SUPERSET) and "relpages → is_big（由它算出）" in top.reason
    assert match.proposed_note(res.candidates) == match.PROPOSED_NOTE % "9003"


def test_registered_partial_entry_lacking_unused_columns_gets_no_note():
    entries = _cat(("9003", _registered(PAGES), PAGES)).entries
    res = match.search_full(entries, "哪些表占的页数多", "SELECT relname, reltuples FROM pg_class")
    assert res.candidates[0].verdict == match.PARTIAL and match.proposed_note(res.candidates) == ""


def test_ordinary_partial_entry_gets_no_note():
    entries = _cat(("9003", "查看表页数", PAGES)).entries
    res = match.search_full(entries, "哪些表占的页数多", "SELECT relname, relpages FROM pg_class")
    assert match.proposed_note(res.candidates) == ""
