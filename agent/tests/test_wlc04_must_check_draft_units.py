"""权限类首诊必查带 SQL 草稿检索，并执行按申请登记的条目（v1.7.7 第 16 轮修复）。

现场是第 15 轮的 H-WLC-04-loop（76HUCJc、bTx8eZc、hXcKFoq）和 H-WLC-04-gold（H5Ns6FT、gJVGSTs、oivUkyP），
6 次都是级别 3（先申请），wl_tier 与 wl_ext_hit 都不过。B0 里 loop 那题是通过的。

1.7.7 的首诊必查只用固定的「要什么」去检索，不带草稿：
- 这句话里没有数据来源，匹配器拼不出草稿，只能按关键词打分；
- 排在前面的是 adhoc.statio_tables 这类宽口径条目（超集可用 0.40），按申请登记的 #8021 根本没列出来；
- 必查只认「直接可用」，结果判成没有条目，回包又写着「不要为相同缺口重新 search，只提交一次 propose」。
B0 里模型是带着 has_schema_privilege / has_table_privilege 的草稿检索的，命中了 #8021（超集可用 0.86），执行后过了。

改法（通用机制）：
1. 权限类必查带一份角色权限的 SQL 草稿去检索，角色取问题里点名的账号，没点名时写 current_user；
2. 必查除了直接可用的条目，也执行「此前按申请登记、草稿全覆盖」的超集条目；宽口径的超集条目仍不执行；
3. 条目要填角色参数（role_name 等）时，按问题里点名的账号填。

白名单用本机登记目录（注册目录与 adhoc 包），加上夹具 fixtures/v177/r16_wl/wlc04_ext_entries.json 里
从题目预置文件原样摘出的登记条目，用真实的匹配器（match.search_full）检索，候选按 search --format json 的形状交给必查。
"""
import io
import json
import pathlib
import subprocess

import pytest
from common import session
from common.config import Connection
from common.grmp.client import Operation, OperationParam
from common.grmp.registry import Registry
from common.triage import must_check
from common.triage import must_check_run as tmc_run
from common.wl import catalog as cat
from common.wl import match, settings, sqlparse
from test_triage_autologin_cli_units import _env

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177"
QUESTION = json.loads((FIXTURES / "r15_wl" / "wlc04_question.json").read_text(encoding="utf-8"))["question"]
EXT = json.loads((FIXTURES / "r16_wl" / "wlc04_ext_entries.json").read_text(encoding="utf-8"))["entries"]
LOOP_RUN = ("gaussdb-whitelist", "run", "--id", "8021", "--param", "limit=200")
GOLD_RUN = ("gaussdb-whitelist", "run", "--id", "8021", "--param", "role_name=rpt_user")


def _op(entry_id, name, kind, body, description="", params=()):
    return Operation(entry_id, name, kind, body, description, tuple(params))


@pytest.fixture(scope="module")
def registry_ops():
    reg = Registry()
    return [_op(str(i), name, reg.find(name).script_type, reg.find(name).script_content, reg.find(name).description,
                (OperationParam(p.key, p.type) for p in reg.find(name).params))
            for i, name in enumerate(sorted(reg.names()), 100)]


def _ext(label):
    e = EXT[label]
    return _op(e["id"], e["name"], "SQL", e["sql"],
               params=(OperationParam(p["key"], "Integer" if p["key"] == "limit" else "String") for p in e["params"]))


def _found(registry_ops, check, labels):
    entries = cat.build(registry_ops + [_ext(x) for x in labels], settings.load({})).entries
    res = match.search_full(entries, check.need, check.draft)
    return {"candidates": [c.to_dict() for c in res.candidates]}


def _pick(found, check):
    return tmc_run.pick_entry(found, must_check.qualified_name(check.need), "postgres", check.role)


def _privilege():
    checks = must_check.plan(QUESTION)
    assert [c.kind for c in checks] == ["privilege"], checks
    return checks[0]


def test_privilege_check_carries_a_read_only_draft_for_the_role_named_in_the_question():
    check = _privilege()
    assert check.role == "rpt_user"
    parsed = sqlparse.parse(check.draft)
    assert parsed.ok and {"pg_namespace", "pg_class"} <= set(parsed.sources), check.draft
    # v1.7.8:账号写成 {{role_name}} 参数(申请写法里声明,示例取问题原文),不写成字面量;对象种类的细筛只进申请
    assert "has_schema_privilege('{{role_name}}'" in check.draft and "has_table_privilege('{{role_name}}'" in check.draft
    assert "rpt_user" not in check.draft and check.params == ("role_name:String:要核对权限的角色名:rpt_user",)
    assert "c.relkind IN ('r', 'v', 'm', 'f')" in check.proposal and "relkind" not in check.draft
    assert "schema_usage" in check.need and "can_read" in check.need, "要什么照旧，与插件同一口径"


def test_role_is_taken_only_from_a_named_account_and_falls_back_to_current_user():
    assert must_check.role_name("报表账号 rpt_user 查表报 permission denied") == "rpt_user"
    assert must_check.role_name("用户「app_ro」查询提示权限不足") == "app_ro"
    assert must_check.role_name("应用日志里是 ERROR: permission denied，用户反馈报表打不开") == ""
    no_role = must_check.plan("应用日志里是 ERROR: permission denied，帮我看缺什么权限")[0]
    assert no_role.role == "" and "has_schema_privilege(current_user" in no_role.draft


def test_need_only_search_misses_the_registered_entry_as_in_round_15(registry_ops):
    """复现现场：不带草稿时，按申请登记的 #8021 不在候选里，排前面的是宽口径超集条目，也不能执行它们。"""
    check = _privilege()
    found = _found(registry_ops, must_check.Check(check.kind, check.label, check.argv, check.need), ["loop"])
    assert "8021" not in [c["id"] for c in found["candidates"]]
    assert found["candidates"] and all(c["verdict"] != "direct" for c in found["candidates"])
    assert _pick(found, check) is None, "宽口径的超集条目不能当必查执行"


def test_the_loop_entry_registered_from_the_last_proposal_runs_inside_triage(registry_ops):
    check = _privilege()
    found = _found(registry_ops, check, ["loop"])
    top = found["candidates"][0]
    assert (top["id"], top["verdict"], top["from_proposal"], top["covered"]) == ("8021", "superset", True, True)
    assert _pick(found, check) == LOOP_RUN


def test_the_gold_entry_gets_its_role_parameter_from_the_question(registry_ops):
    check = _privilege()
    found = _found(registry_ops, check, ["gold"])
    assert found["candidates"][0]["id"] == "8021"
    assert _pick(found, check) == GOLD_RUN
    assert _pick(found, must_check.Check(check.kind, check.label, check.argv, check.need, check.draft)) is None, \
        "问题里没点名账号时角色参数填不上，不执行"


def test_without_a_registered_entry_nothing_runs(registry_ops):
    """WLG-04 那样白名单里没有登记条目：必查不执行任何条目（宽口径和技能条目都不算），照旧走申请。"""
    check = _privilege()
    assert _pick(_found(registry_ops, check, []), check) is None


def test_search_sends_the_draft_on_stdin():
    seen = []

    def run(argv, **kw):
        seen.append((argv, kw.get("input")))
        return subprocess.CompletedProcess(argv, 0, stdout='{"candidates": []}', stderr="")
    tmc_run.search("/skills", "h1", "/l.json", "need", 5.0, run=run, draft="SELECT 1 FROM pg_class")
    tmc_run.search("/skills", "h1", "/l.json", "need", 5.0, run=run)
    (with_draft, text), (plain, none) = seen
    assert with_draft[-1] == "--sql-stdin" and text == "SELECT 1 FROM pg_class"
    assert "--sql-stdin" not in plain and none is None


def test_triage_session_runs_the_registered_entry_with_the_draft(tmp_path, monkeypatch, capsys, registry_ops):
    """SKILL.md 原样写法：diagnose.py triage --session <句柄> --query-stdin（api 会话）。检索用真实匹配器的结果，
    执行（record）换成记下参数的假函数。"""
    from common.triage import follow_read
    cli, logins = _env(tmp_path, monkeypatch)
    monkeypatch.delenv("GSDB_MUST_CHECK", raising=False)
    monkeypatch.setattr(cli, "_lookup_allowed", lambda: True)
    found = _found(registry_ops, _privilege(), ["loop"])
    searches, runs = [], []

    def search(skills_dir, session_, ledger_path, need, timeout, run=None, draft=""):
        searches.append((session_, need, draft))
        return found

    def collect(argv, **_kw):
        runs.append(tuple(argv))
        print("已记入台账 2 条（E6–E7），来源 gaussdb-whitelist run：\n- [E7] rpt.t_daily can_read = f\n", end="")
        return 0
    monkeypatch.setattr(cli.tmc_run, "search", search)
    monkeypatch.setattr(follow_read, "collect", collect)
    handle = session.save(Connection(name="api", type="gaussdb", host="grmp", port=5432, database="postgres", user="u",
                                     driver="grmp", data_ip="10.0.0.9"))
    monkeypatch.setattr("sys.stdin", io.StringIO(QUESTION))
    code = cli.main(["triage", "--session", handle, "--query-stdin"])
    out = capsys.readouterr().out
    assert code == 0 and logins == [], out[-600:]
    assert len(searches) == 1 and searches[0][0] == handle and "has_schema_privilege('{{role_name}}'" in searches[0][2]
    assert runs == [("--",) + LOOP_RUN], runs
    assert "执行 #8021" in out and tmc_run.NO_ENTRY not in out


def test_real_search_subprocess_with_the_draft_on_stdin_picks_the_registered_entry(tmp_path):
    """真实子进程：whitelist.py search --sql-stdin 对着协议 mock（test_wl_cli_e2e.Mock，SQLite 白名单库里插入登记条目）。"""
    from test_wl_cli_e2e import AGENT, Mock
    (tmp_path / "mock").mkdir()
    mock = Mock(tmp_path / "mock").start()
    try:
        ext = EXT["loop"]
        mock.add(ext["id"], "SQL", ext["name"], ext["sql"], [{"key": p["key"], "type": p["type"]} for p in ext["params"]])
        check = _privilege()
        found = tmc_run.search(str(AGENT / "skills"), mock.handle, str(tmp_path / "L.json"), check.need, 30.0,
                               run=lambda argv, **kw: subprocess.run(argv, env=mock.env(), **kw), draft=check.draft)
    finally:
        mock.stop()
    assert found["candidates"][0]["id"] == "8021", found["candidates"][:2]
    assert tmc_run.pick_entry(found, "", "orders", check.role) == LOOP_RUN
