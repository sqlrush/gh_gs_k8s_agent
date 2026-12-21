"""L0 · 草稿列判定修正(common/wl/matchcols.py、match.py)。

- 草稿里的列在所写视图里没有、列字典里别的视图也没有:提示「可能写错」,另按去掉这一列再配,不因它判部分覆盖;
  条目本身列出了这一列(GaussDB 独有的列)时,照样排在前面。
- 部分覆盖、但有「要什么」里点名的列:下一步叫先执行它取这几列,缺的再申请。
"""
import pathlib
import sys

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))
sys.path.insert(0, str(AGENT / "tests"))

from common.grmp.client import Operation  # noqa: E402
from common.wl import catalog as cat  # noqa: E402
from common.wl import match, matchcols, settings, sqlparse  # noqa: E402
from common.wl.localdefs import LocalDef  # noqa: E402
from test_wl_cli_units import Client, Runner, _run, env  # noqa: E402,F401  (env 是 pytest 夹具)
from common.evidence import wl_proposals  # noqa: E402

D, S, P, U, N = match.DIRECT, match.SUPERSET, match.PARTIAL, match.USE_SKILL, match.NOT_RUNNABLE


def _cat(*ops, local=None, owners=None):
    return cat.build([Operation(i, n, "SQL", body) for i, n, body in ops], settings.load({}), local=local or {},
                     owners=owners or {})


DB_ATTRS = ("41", "库属性", "SELECT datname, encoding, datconnlimit FROM pg_database")
DB_STATS = ("42", "库级统计", "SELECT datname, xact_commit, xact_rollback FROM pg_stat_database")
CATALOG = _cat(DB_ATTRS, DB_STATS)


# ---------------------------------------------------------------- 字典里没有的列

def test_unknown_column_gets_hint_and_does_not_make_partial():
    res = match.search_full(CATALOG.entries, "各库连接上限", "SELECT datname, datconnlimit, conn_cap_x FROM pg_database")
    note = next(n for n in res.notes if "conn_cap_x" in n)
    assert "可能写错" in note and "GaussDB 独有" in note and "不要写它的取值" in note
    top = res.candidates[0]
    assert top.entry.id == "41" and top.verdict == D and top.covered and not top.missing
    assert match.next_step(res.candidates, [], True, "各库连接上限").startswith("用首选的直接可用")


def test_entry_that_lists_the_column_still_ranks_first():
    """GaussDB 独有的列:字典里没有,但条目明写了它 —— 这个条目照样排第一(去掉列的那次配法得分略打折)。"""
    c = _cat(DB_ATTRS, ("43", "库属性带扩展列", "SELECT datname, datconnlimit, conn_cap_x FROM pg_database"))
    res = match.search_full(c.entries, "各库连接上限", "SELECT datname, datconnlimit, conn_cap_x FROM pg_database")
    assert [x.entry.id for x in res.candidates[:2]] == ["43", "41"]
    assert res.candidates[0].score > res.candidates[1].score


def test_no_hint_when_source_not_in_dictionary_or_need_only():
    assert not match.search_full(CATALOG.entries, "x", "SELECT foo_x FROM app_table").notes
    res = match.search_full(CATALOG.entries, "pg_database 的 datconnlimit 和 owner_flag_x", "")
    assert not any("可能写错" in n for n in res.notes)


def test_without_drops_columns_and_keeps_base():
    base = sqlparse.parse("SELECT datname, conn_cap_x FROM pg_database WHERE conn_cap_x > 0")
    reduced = matchcols.without(base, ["CONN_CAP_X"])
    assert reduced.columns == ("datname",) and "conn_cap_x" not in reduced.refs and reduced.filters == ()
    assert base.columns == ("datname", "conn_cap_x") and base.filters == ("conn_cap_x",)
    assert matchcols.weight_of(reduced) < 1.0 == matchcols.weight_of(base) == matchcols.weight_of(None)


def test_misplaced_note_names_one_view_per_family():
    res = match.search_full(CATALOG.entries, "x", "SELECT datname, datconnlimit, numbackends FROM pg_database")
    note = next(n for n in res.notes if "numbackends" in n)
    assert "属于视图 pg_stat_database" in note and "summary_stat_database" not in note


# ---------------------------------------------------------------- 部分覆盖、但有点名的列

def test_partial_with_named_column_says_run_first_then_propose():
    need = "各库的连接上限 datconnlimit 与当前连接数"
    res = match.search_full(CATALOG.entries, need, "SELECT datname, datconnlimit, numbackends FROM pg_database")
    top = res.candidates[0]
    assert top.entry.id == "41" and top.verdict == P and top.missing == ("列 numbackends",)
    step = match.next_step(res.candidates, [], True, need)
    assert step.startswith("#41（库属性）只部分覆盖（缺 列 numbackends），但有「要什么」里点名的列 datconnlimit")
    assert "先执行它取这几列（run --id 41" in step and "缺的再 propose" in step
    assert match.wants_proposal(res.candidates, [], True, need)


def test_partial_without_named_column_keeps_proposal_step():
    need = "各库的连接上限与当前连接数"
    res = match.search_full(CATALOG.entries, need, "SELECT datname, datconnlimit, numbackends FROM pg_database")
    step = match.next_step(res.candidates, [], True, need)
    assert step.startswith("前几名候选都只部分覆盖") and "先执行它" not in step


def test_named_column_rule_skips_skill_and_blocked_entries():
    skill_sql = "SELECT datname, datconnlimit FROM pg_database"
    c = _cat(("44", "health.dbattrs", skill_sql),
             ("45", "库属性并清理", "SELECT datname, datconnlimit, pg_terminate_backend(1) AS t FROM pg_database"),
             local={"health.dbattrs": LocalDef("health.dbattrs", skill_sql, "health", "库属性")},
             owners={"health.dbattrs": "gaussdb-health"})
    res = match.search_full(c.entries, "datconnlimit", "SELECT datname, datconnlimit, numbackends FROM pg_database")
    assert {x.verdict for x in res.candidates} <= {U, N} and len(res.candidates) == 2
    assert match.partial_with_named(res.candidates, "datconnlimit") is None


def test_partial_how_mentions_running_for_the_columns_it_has():
    res = match.search_full(CATALOG.entries, "x", "SELECT datname, datconnlimit, numbackends FROM pg_database")
    by_id = {x.entry.id: x for x in res.candidates}
    assert "其余列能取到" in by_id["41"].how and "run --id 41" in by_id["41"].how
    assert "其余列能取到" not in by_id["42"].how and "没有更合适的候选时改走申请" in by_id["42"].how


def test_cli_next_uses_named_columns(env):
    code, out, _t, _e = _run(["search", "--need", "各库冲突里的 confl_lock", "--sql",
                              "SELECT datname, confl_lock, numbackends FROM pg_stat_database_conflicts", "--format", "json"])
    assert code == 0 and out["candidates"][0]["verdict"] == "partial"
    assert "先执行它取这几列" in out["next"] and "confl_lock" in out["next"] and out["propose_template"]


# ---------------------------------------------------------------- 不予执行的覆盖条目记进台账(带 --ledger 时)

BLOCKED_SQL = "SELECT datname, confl_lock, pg_terminate_backend(1) AS t FROM pg_stat_database_conflicts"
NEED, DRAFT = "各库冲突", "SELECT datname, confl_lock FROM pg_stat_database_conflicts"


def _blocked_env(env, monkeypatch):
    env["runner"] = Runner(Client([Operation("46", "冲突统计并清理", "SQL", BLOCKED_SQL)]))
    calls = []
    monkeypatch.setattr(wl_proposals, "attach_blocked", lambda path, cands: calls.append((path, cands)) or 1,
                        raising=False)
    return calls


def test_blocked_cover_goes_to_ledger_when_ledger_given(env, monkeypatch, tmp_path):
    calls = _blocked_env(env, monkeypatch)
    ledger = str(tmp_path / "ledger.json")
    code, out, _t, _e = _run(["search", "--need", NEED, "--sql", DRAFT, "--ledger", ledger, "--format", "json"])
    assert code == 0 and "ledger_error" not in out
    assert len(calls) == 1 and calls[0][0] == ledger
    assert calls[0][1][0]["id"] == "46" and calls[0][1][0]["verdict"] == "not_runnable" and calls[0][1][0]["covered"]


def test_no_ledger_or_no_blocked_cover_means_no_call(env, monkeypatch, tmp_path):
    calls = _blocked_env(env, monkeypatch)
    assert _run(["search", "--need", NEED, "--sql", DRAFT, "--format", "json"])[0] == 0
    env["runner"] = Runner(Client([Operation("47", "冲突统计", "SQL", DRAFT)]))
    assert _run(["search", "--need", NEED, "--sql", DRAFT, "--ledger", str(tmp_path / "l.json"),
                 "--format", "json"])[0] == 0
    assert calls == []


def test_ledger_failure_is_reported_but_search_still_succeeds(env, monkeypatch, tmp_path):
    _blocked_env(env, monkeypatch)

    def boom(path, cands):
        raise OSError("台账写不上")
    monkeypatch.setattr(wl_proposals, "attach_blocked", boom, raising=False)
    args = ["search", "--need", NEED, "--sql", DRAFT, "--ledger", str(tmp_path / "l.json")]
    code, out, _t, _e = _run(args + ["--format", "json"])
    assert code == 0 and out["ledger_error"] == "OSError: 台账写不上" and out["candidates"]
    code, _o, text, _e = _run(args)
    assert code == 0 and "不予执行的覆盖条目没记进台账：OSError: 台账写不上" in text
