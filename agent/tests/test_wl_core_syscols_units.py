"""L0 · 系统视图列字典(common/wl/syscols.py、data/catalog_columns.json)与用它补充的匹配(matchcols.py)。

字典加载、列名反查视图、SELECT * 按字典展开、草稿列与视图对不上时的提示与纠正、覆盖所需数据但不予执行的条目怎么说。
"""
import json
import pathlib
import sys

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.grmp.client import Operation, OperationParam  # noqa: E402
from common.wl import catalog as cat  # noqa: E402
from common.wl import cmds, match, matchcols, settings, syscols  # noqa: E402
from common.wl.data import gen_catalog_columns as gen  # noqa: E402

D, S, P, U, N = match.DIRECT, match.SUPERSET, match.PARTIAL, match.USE_SKILL, match.NOT_RUNNABLE


def _op(i, name, body, params=()):
    return Operation(id=i, name=name, cmd_type="SQL", cmd=body,
                     params=tuple(OperationParam(n, t, True, d) for n, t, d in params))


OPS = [
    _op("56", "查看数据库相关信息 1", "SELECT datname, encoding, datcollate, datconnlimit FROM pg_database"),
    _op("601", "查看备库冲突", "SELECT datname, confl_lock, confl_snapshot FROM pg_stat_database_conflicts"),
    _op("611", "库级统计", "SELECT datname, numbackends, xact_commit FROM pg_stat_database"),
    _op("801", "adhoc.activity", "SELECT * FROM pg_stat_activity LIMIT {{limit}}", [("limit", "Integer", "行数上限")]),
    _op("804", "adhoc.replication", "SELECT * FROM pg_stat_replication"),
    _op("806", "adhoc.custom", "SELECT * FROM app_audit_log"),
]
CATALOG = cat.build(OPS, settings.load({}), local={}, owners={})


def _entry(cid, catalog=CATALOG):
    return next(e for e in catalog.entries if e.id == cid)


# ---------------------------------------------------------------- 字典加载

def test_dictionary_ships_with_skill_and_loads():
    dic = syscols.load()
    assert not dic.load_error and len(dic.views) > 400 and len(dic.columns) > 1000
    assert "5.0.3" in dic.product
    assert dic.views_of("datconnlimit") == ("pg_database",)
    assert "datconnlimit" in dic.columns_of("pg_catalog.pg_database")
    assert "xact_start" in dic.columns_of("dbe_perf.session_stat_activity")
    assert dic.columns_of("information_schema.columns") and dic.columns_of("app_audit_log") is None


def test_dictionary_file_has_both_maps_and_source_note():
    data = json.loads(pathlib.Path(syscols.DATA_FILE).read_text(encoding="utf-8"))
    assert set(data) == {"source", "views", "columns", "functions"}        # rc7:另有审计类函数的输出列
    assert data["source"]["schemas"] == ["pg_catalog", "information_schema", "dbe_perf"]
    assert data["source"]["functions"] == len(data["functions"]) and "pg_query_audit" in data["functions"]
    assert all(v in data["columns"][c] for v, cols in list(data["views"].items())[:50] for c in cols)
    assert (pathlib.Path(syscols.DATA_FILE).parent / "README.md").exists()


def test_view_key_falls_back_to_synonym_family():
    dic = syscols.load()
    assert dic.view_key("PG_CATALOG.PG_STAT_ACTIVITY") == "pg_stat_activity"
    assert dic.view_key("gs_stat_activity") == "pg_stat_activity"          # 同类视图归一后再查
    assert dic.columns_of_all(["pg_database", "pg_roles"]) >= {"datconnlimit", "rolconnlimit"}
    assert dic.columns_of_all(["pg_database", "app_audit_log"]) is None


def test_distinct_only_for_columns_in_few_views():
    dic = syscols.load()
    assert dic.distinct("datconnlimit") and dic.distinct("xact_start")
    assert not dic.distinct("datname") and not dic.distinct("no_such_column")


def test_missing_or_broken_file_degrades_with_reason(tmp_path):
    bad = tmp_path / "x.json"
    bad.write_text("{not json", encoding="utf-8")
    for path in (str(tmp_path / "none.json"), str(bad)):
        dic = syscols.load(path)
        assert dic.load_error and not dic.views and dic.views_of("datname") == ()


def test_views_only_file_derives_reverse_map(tmp_path):
    f = tmp_path / "v.json"
    f.write_text(json.dumps({"views": {"pg_a": ["x", "y"], "dbe_perf.b": ["y"]}}), encoding="utf-8")
    dic = syscols.load(str(f))
    assert dic.views_of("y") == ("dbe_perf.b", "pg_a") and dic.views_of("x") == ("pg_a",)


def test_generator_builds_both_maps_from_exported_text():
    rows = gen.parse_rows("pg_catalog|pg_database|datname|1\npg_catalog|pg_database|datconnlimit|8\n"
                          "dbe_perf|locks|pid|2\nbad line\n(3 rows)\n")
    data = gen.build(rows, gen._product("(openGauss-lite 5.0.3 build x)  compiled"))
    assert data["views"] == {"dbe_perf.locks": ["pid"], "pg_database": ["datname", "datconnlimit"]}
    assert data["columns"]["datconnlimit"] == ["pg_database"]
    assert data["source"]["product"] == "openGauss-lite 5.0.3 build x compiled"
    assert "pg_attribute" in gen.SQL and "dbe_perf" in gen.SQL


# ---------------------------------------------------------------- 列反查视图

def test_need_with_column_only_finds_entry_reading_its_view():
    """「要什么」只写了列、没写表:按列反查到 pg_database,配到读它的条目。"""
    res = match.search_full(CATALOG.entries, "各库的连接数上限 datconnlimit", "")
    assert res.candidates[0].entry.id == "56" and res.candidates[0].covered
    assert any("datconnlimit" in n and "pg_database" in n for n in res.notes)


def test_need_with_common_word_only_stays_keyword_search():
    assert match.need_draft("看一下 state 和 datname", CATALOG.entries) is None or \
        not match.search_full(CATALOG.entries, "看一下 state 和 datname", "").notes


# ---------------------------------------------------------------- SELECT * 展开

def test_star_entry_expanded_by_dictionary():
    cols, sure = matchcols.entry_columns(_entry("804"))
    assert sure and "sync_state" in cols and "receiver_replay_location" in cols
    cols2, sure2 = matchcols.entry_columns(_entry("806"))        # 字典里没有的来源:列不确知,照旧宽松
    assert not sure2 and not cols2


def test_star_entry_matched_by_column_name_in_need():
    res = match.search_full(CATALOG.entries, "备机回放位置 receiver_replay_location", "")
    assert res.candidates[0].entry.id == "804" and res.candidates[0].covered


def test_star_entry_lacks_column_of_another_view_but_not_unknown_names():
    _d, cands = match.search(CATALOG.entries, "复制", "SELECT application_name, datconnlimit FROM pg_stat_replication")
    rep = next(c for c in cands if c.entry.id == "804")
    assert rep.verdict == P and "列 datconnlimit" in rep.missing
    _d, cands = match.search(CATALOG.entries, "复制", "SELECT application_name, replay_lsn FROM pg_stat_replication")
    assert cands[0].entry.id == "804" and cands[0].verdict in (D, S) and not cands[0].missing
    _d, cands = match.search(CATALOG.entries, "审计", "SELECT anything FROM app_audit_log")
    assert cands[0].entry.id == "806" and not cands[0].missing


def test_star_columns_count_as_keywords():
    assert match.keyword_score("sync_state", _entry("804")) > 0


# ---------------------------------------------------------------- 视图纠错

def test_column_in_wrong_view_gets_note_and_rematch():
    res = match.search_full(CATALOG.entries, "各库连接上限", "SELECT datname, datconnlimit FROM pg_stat_database")
    assert any("列 datconnlimit 不在 pg_stat_database 里，属于视图 pg_database" in n for n in res.notes)
    assert res.candidates[0].entry.id == "56" and res.candidates[0].covered
    assert res.draft.sources == ("pg_stat_database",)                      # 展示的仍是原样的草稿


def test_misplaced_keeps_original_source_still_needed():
    base = match.sqlparse.parse("SELECT numbackends, datconnlimit FROM pg_stat_database")
    _b, drafts, notes = matchcols.alternatives(base, False)
    assert drafts[0] is base and drafts[1].sources == ("pg_stat_database", "pg_database") and notes


def test_no_note_when_columns_fit_or_source_unknown():
    for sql in ("SELECT datname, numbackends FROM pg_stat_database", "SELECT datconnlimit FROM app_audit_log"):
        assert not match.search_full(CATALOG.entries, "x", sql).notes, sql


# ---------------------------------------------------------------- 覆盖所需数据、但不予执行

BLOCKED_OPS = [
    _op("611", "库级统计", "SELECT datname, numbackends FROM pg_stat_database"),
    _op("905", "库连接上限并清理", "SELECT datname, datconnlimit, pg_terminate_backend(1) AS t FROM pg_database"),
]
BLOCKED = cat.build(BLOCKED_OPS, settings.load({}), local={}, owners={})


def test_next_step_names_blocked_entry_that_covers_the_data():
    _d, cands = match.search(BLOCKED.entries, "各库连接上限", "SELECT datname, datconnlimit FROM pg_database")
    blocked = match.blocked_cover(cands)
    assert blocked is not None and blocked.entry.id == "905" and blocked.verdict == N
    step = match.next_step(cands, [], True)
    assert step.startswith("回答里要写明：白名单里有条目 #905（库连接上限并清理）可取这项数据，但因「非只读")
    assert "不予执行" in step and "propose" in step and match.wants_proposal(cands, [], True)


def test_blocked_entry_without_draft_still_gets_proposal_template():
    _d, cands = match.search(BLOCKED.entries, "各库连接上限 datconnlimit", "")
    assert match.next_step(cands, [], False).startswith("回答里要写明：白名单里有条目 #905")
    assert match.wants_proposal(cands, [], False)
    assert cmds.NO_DRAFT_SQL in cmds.propose_template("")


def test_runnable_cover_wins_over_blocked_entry():
    c = cat.build(BLOCKED_OPS + [OPS[0]], settings.load({}), local={}, owners={})
    _d, cands = match.search(c.entries, "各库连接上限", "SELECT datname, datconnlimit FROM pg_database")
    assert "回答里要写明" not in match.next_step(cands, [], True)
