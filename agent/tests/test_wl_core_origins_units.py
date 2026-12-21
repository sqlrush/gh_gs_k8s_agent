"""按条目正文里的原始列判覆盖(common/wl/matchorigins.py,v1.7.3 rc6)。

条目输出列换了名(列 AS 别名)、或用 CASE、函数由几列算出来时,草稿要的原始列也算取得到;
草稿只在函数调用里用的列(has_table_privilege(c.oid, …) 的 oid),条目要原样改名或在同一个函数里用它才算;
聚合、只在 WHERE 里用到的列不算。系统表的隐藏列 oid 不报「不在这个来源里」。SQL 与名字都是合成输入。
"""
import pathlib
import sys

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.grmp.client import Operation, OperationParam  # noqa: E402
from common.wl import catalog as cat  # noqa: E402
from common.wl import localsql_hint, match, matchcols, matchorigins, settings, sqlparse  # noqa: E402

LIMIT = (OperationParam("limit", "Integer", True, "行数上限"),)
INDEX_ENTRY = ("SELECT n.nspname AS schema_name, r.relname AS table_name, c.relname AS index_name, "
               "i.indisusable AS index_usable, pg_get_indexdef(c.oid) AS index_def FROM pg_class c "
               "JOIN pg_index i ON c.oid = i.indexrelid JOIN pg_class r ON i.indrelid = r.oid "
               "JOIN pg_namespace n ON r.relnamespace = n.oid LIMIT {{limit}}")
GRANT_ENTRY = ("SELECT n.nspname AS schema_name, c.relname AS object_name, "
               "CASE c.relkind WHEN 'S' THEN 'sequence' WHEN 'v' THEN 'view' ELSE 'table' END AS object_type, "
               "pg_get_userbyid(c.relowner) AS owner, has_schema_privilege('app_ro', n.oid, 'USAGE') AS schema_usage, "
               "has_table_privilege('app_ro', c.oid, 'SELECT') AS can_read FROM pg_namespace n "
               "JOIN pg_class c ON c.relnamespace = n.oid WHERE n.nspname IN ('app') LIMIT {{limit}}")
SIZE_ENTRY = ("SELECT n.nspname AS schemaname, c.relname, c.relkind, pg_total_relation_size(c.oid) AS total_bytes "
              "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace LIMIT {{limit}}")
GRANT_DRAFT = ("SELECT n.nspname, c.relname, c.relkind, has_table_privilege('app_ro', c.oid, 'SELECT') AS can_select "
               "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
               "WHERE n.nspname = 'app' AND c.relkind IN ('r', 'v') ORDER BY 1, 2")


def _name(sql, tag="000000"):
    return cat.proposed_script_name(sqlparse.parse(sql).sources[0], tag + "0" * 58)


def _cat(*ops):
    return cat.build([Operation(i, n, "SQL", body, params=LIMIT) for i, n, body in ops],
                     settings.load({}), local={}, owners={})


def _entry(sql, name="查看对象"):
    return _cat(("9100", name, sql)).entries[0]


# ---------------------------------------------------------------- 解析:输出项取自哪些原始列

def test_parse_records_where_each_output_comes_from():
    p = sqlparse.parse(GRANT_ENTRY)
    origins = {name: (pairs, plain) for name, pairs, plain in p.origins}
    assert origins["schema_name"] == ((("nspname", ()),), True)
    assert origins["object_type"] == ((("relkind", ()),), False)
    assert origins["owner"] == ((("relowner", ("pg_get_userbyid",)),), False)
    assert origins["can_read"] == ((("oid", ("has_table_privilege",)),), False)


def test_parse_skips_aggregates_subqueries_and_windows():
    p = sqlparse.parse("SELECT max(relpages) AS mp, (SELECT count(*) FROM pg_index x WHERE x.indrelid = c.oid) AS n, "
                       "row_number() OVER (ORDER BY relpages) AS rn, relname FROM pg_class c")
    assert [name for name, _pairs, _plain in p.origins] == ["relname"]


def test_draft_records_columns_used_only_inside_functions():
    p = sqlparse.parse(GRANT_DRAFT)
    assert dict(p.wrapped) == {"oid": ("has_table_privilege",)}


# ---------------------------------------------------------------- 覆盖判定:正例

def test_alias_covers_the_original_column():
    e = _entry(INDEX_ENTRY)
    draft = sqlparse.parse("SELECT c.relname, i.indisusable FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid")
    lacks = matchcols.lacks_column(e, draft)
    assert not lacks("indisusable") and not lacks("nspname") and lacks("indisvalid")
    renamed = dict(matchcols.renamed_columns(e, ["indisusable", "relname"], draft))
    assert renamed["indisusable"] == (("index_usable", True),)
    assert renamed["relname"] == (("table_name", True), ("index_name", True))


def test_case_and_function_outputs_cover_the_columns_they_read():
    e = _entry(GRANT_ENTRY)
    c = match.judge_entry(e, "账号权限", sqlparse.parse(GRANT_DRAFT), "")
    assert c.covered and c.verdict == match.SUPERSET and not c.missing
    assert "relkind → object_type（由它算出）" in c.reason and "nspname → schema_name" in c.reason
    assert c.local_sql_hint == localsql_hint.RENAMED_HINT          # 有派生列:不替模型猜本地 SQL 写法


def test_registered_entry_with_renamed_columns_ranks_first_and_leads():
    entries = _cat(("9101", "查看表大小", SIZE_ENTRY), ("9102", _name(GRANT_ENTRY), GRANT_ENTRY)).entries
    res = match.search_full(entries, "只读账号在 app 模式下缺哪些对象权限", GRANT_DRAFT)
    first = res.candidates[0]
    assert first.entry.id == "9102" and first.covered
    assert match.proposed_note(res.candidates) == match.PROPOSED_NOTE % "9102"
    size = next(c for c in res.candidates if c.entry.id == "9101")
    assert not size.covered and "列 oid" in size.missing                 # 算大小的 oid 不算覆盖权限判断


def test_registered_entry_answering_with_other_columns_still_leads_when_mostly_covered():
    entries = _cat(("9103", _name(INDEX_ENTRY, "abcdef"), INDEX_ENTRY)).entries
    draft = ("SELECT c.relname AS index_name, i.indisvalid, i.indisusable FROM pg_index i "
             "JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_class t ON t.oid = i.indrelid "
             "JOIN pg_namespace n ON n.oid = t.relnamespace WHERE n.nspname = 'app' AND t.relname = 't_order'")
    res = match.search_full(entries, "索引是否可用", draft)
    top = res.candidates[0]
    assert top.entry.id == "9103" and top.verdict == match.PARTIAL and top.missing == ("列 indisvalid",)
    assert match.proposed_note(res.candidates) == match.PROPOSED_PARTIAL_NOTE % ("9103", "indisvalid")


# ---------------------------------------------------------------- 覆盖判定:反例

def test_function_wrapped_column_needs_the_same_function():
    e = _entry(SIZE_ENTRY)
    assert matchcols.lacks_column(e, sqlparse.parse(GRANT_DRAFT))("oid")
    plain = sqlparse.parse("SELECT c.oid, c.relname FROM pg_class c")          # 草稿直接要 oid:算出的也算
    assert not matchcols.lacks_column(e, plain)("oid")


def test_aggregate_and_where_only_columns_do_not_cover():
    agg = _entry("SELECT relkind, max(relpages) AS max_pages FROM pg_class GROUP BY relkind")
    where = _entry("SELECT relname FROM pg_class WHERE relpages > 1000")
    draft = sqlparse.parse("SELECT relname, relpages FROM pg_class")
    assert matchcols.lacks_column(agg, draft)("relpages")
    assert matchcols.lacks_column(where, draft)("relpages")


def test_unrelated_registered_entry_on_the_same_sources_is_not_pushed():
    entries = _cat(("9104", _name(GRANT_ENTRY), GRANT_ENTRY)).entries
    res = match.search_full(entries, "哪些表最大", "SELECT c.relname, c.relpages, c.reltuples FROM pg_class c "
                                                 "ORDER BY c.relpages DESC LIMIT 10")
    top = res.candidates[0]
    assert top.verdict == match.PARTIAL and not top.covered
    assert match.proposed_note(res.candidates) == ""                  # 草稿的列只取得到少一半:不叫先执行


def test_entry_outputting_the_column_itself_is_unchanged():
    e = _entry("SELECT relname, relpages FROM pg_class LIMIT {{limit}}")
    draft = sqlparse.parse("SELECT relname, relpages FROM pg_class")
    c = match.judge_entry(e, "表页数", draft, "")
    assert c.covered and "换了名" not in c.reason
    assert matchorigins.column_origins(e.parsed) == {}


# ---------------------------------------------------------------- 本地 SQL 建议

def test_local_hint_renames_one_to_one_aliases():
    e = _entry("SELECT n.nspname AS schema_name, c.relname AS object_name FROM pg_class c "
               "JOIN pg_namespace n ON n.oid = c.relnamespace LIMIT {{limit}}")
    draft = sqlparse.parse("SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                           "WHERE n.nspname = 'nspname' ORDER BY c.relname")
    c = match.judge_entry(e, "对象", draft, "")
    assert c.verdict == match.SUPERSET
    assert c.local_sql_hint == ("SELECT schema_name, object_name FROM t WHERE schema_name = 'nspname' "
                                "ORDER BY object_name")


def test_local_hint_gives_up_on_ambiguous_renames():
    renames = (("relname", (("table_name", True), ("index_name", True))),)
    assert localsql_hint.simple_renames(renames) is None
    assert localsql_hint.local_hint(sqlparse.parse("SELECT relname FROM pg_class"), _entry(INDEX_ENTRY), renames) \
        == localsql_hint.RENAMED_HINT


# ---------------------------------------------------------------- 系统表的隐藏列

def test_hidden_oid_is_not_reported_as_misplaced():
    _base, drafts, notes = matchcols.alternatives(sqlparse.parse(GRANT_DRAFT), False)
    assert notes == [] and len(drafts) == 1
    assert matchcols.absent_columns(sqlparse.parse(GRANT_DRAFT), GRANT_DRAFT) == []
