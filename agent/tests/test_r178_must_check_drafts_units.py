"""系统目录类首诊必查都带 SQL 草稿检索,对象与账号写成参数(v1.7.8,common/triage/must_check.py DRAFTS)。

1.7.7 只有权限类带草稿,全局索引、触发器、外键前导索引、表持久性、主键序列这几类只拿固定的「要什么」去检索:
  · 「要什么」里没有完整的数据来源,匹配器按关键词打分,按申请登记的条目(全局索引 #8031、外键 #8032)只是超集或
    部分覆盖,必查判成没有可执行条目,模型再花一步检索、甚至为同一缺口重新申请;
  · 权限类草稿里的账号写成字面量('rpt_user'),照抄进申请就是写死账号的 SQL,对象种类也没筛(序列、索引也列出来);
  · 检索结果的「下一步」写着「没给草稿时只能按关键词找……或补上草稿再检索一次」,模型照做又检索一次。
登记条目是从预置的扩展白名单原样摘出的(tests/fixtures/v177/r16_wl/r178_ext_entries.json),检索用真实的匹配器
(match.search_full),候选按 search --format json 的形状交给必查;命令按 SKILL.md 的原样写法
(diagnose.py triage --session <句柄> --query-stdin)执行。
"""
import io
import json
import pathlib
import re

import pytest
from common import session
from common.config import Connection
from common.grmp.client import Operation, OperationParam
from common.grmp.registry import Registry
from common.kb import version_facts
from common.triage import must_check
from common.triage import must_check_run as tmc_run
from common.wl import catalog as cat
from common.wl import cmds, match, propose_check, settings, sqlparse, syscols
from test_triage_autologin_cli_units import _env

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177"
EXT = json.loads((FIXTURES / "r16_wl" / "r178_ext_entries.json").read_text(encoding="utf-8"))["entries"]
PRIVILEGE_Q = json.loads((FIXTURES / "r15_wl" / "wlc04_question.json").read_text(encoding="utf-8"))["question"]
OG503 = "openGauss 5.0.3 build 89d339ca compiled at 2024-06-29 02:40:58 commit 0 last mr"
QUESTIONS = {
    "global_index": "orderdb 上按 trade_no 查 acct.t_trade 很慢，上午 DBA 做过分区维护，把 2024 年的老分区删掉了。",
    "fk_index": "orderdb 上清理客户主表 acct.t_customer 的作业很慢，2000 个注销客户要删十几分钟。",
    "trigger": "acct.t_voucher 上写流水的触发器好像没生效，帮我看看。",
    "persistence": "实例重启后 acct.t_session_cache 表里的数据全没了，库里还有没有别的表也这样？",
    "dup_key": '新建凭证报 ERROR: duplicate key value violates unique constraint "t_voucher_pkey"，表是 acct.t_voucher。',
}
NAMED_PARAMS = ("schema_name:String:模式名:", "table_name:String:表名:")
_ALIAS = re.compile(r"\b(?:FROM|JOIN)\s+(pg_\w+)\s+(\w+)", re.I)
_REF = re.compile(r"\b([a-z]{1,3})\.([a-z_]+)\b")


def _check(kind, query=None):
    checks = [c for c in must_check.plan(query or QUESTIONS[kind]) if c.lookup]
    assert [c.kind for c in checks] == [kind], checks
    return checks[0]


@pytest.fixture(scope="module")
def registry_ops():
    reg = Registry()
    return [Operation(str(i), name, reg.find(name).script_type, reg.find(name).script_content, reg.find(name).description,
                      tuple(OperationParam(p.key, p.type) for p in reg.find(name).params))
            for i, name in enumerate(sorted(reg.names()), 100)]


def _found(registry_ops, check, label):
    e = EXT[label]
    ext = Operation(e["id"], e["name"], "SQL", e["sql"], "", tuple(OperationParam(p["key"], "String") for p in e["params"]))
    entries = cat.build(registry_ops + [ext], settings.load({})).entries
    return {"candidates": [c.to_dict() for c in match.search_full(entries, check.need, check.draft).candidates]}


def _problems(sql, params):
    parsed = sqlparse.parse(sql)
    declared = [propose_check.parse_param(p)[0] for p in params]
    return (propose_check.readonly_problems(sql, False) + propose_check.structure_problems(sql, parsed, declared, "business")
            + version_facts.sql_problems(sql, (), OG503))


def _unknown_columns(sql):
    """申请 SQL 里「别名.列」在列字典里查不到的(别名取 FROM / JOIN 后面的系统表;oid 是隐藏的系统列,字典里不列)。"""
    dic, aliases = syscols.load(), {alias: table for table, alias in _ALIAS.findall(sql)}
    out = []
    for alias, col in _REF.findall(sql):
        cols = dic.columns_of(aliases[alias]) if alias in aliases else None
        if cols is not None and col not in cols and col != "oid":
            out.append("%s.%s" % (aliases[alias], col))
    return out


@pytest.mark.parametrize("kind", sorted(QUESTIONS))
def test_each_system_catalog_check_searches_with_a_draft_that_names_the_table_as_parameters(kind):
    check = _check(kind)
    parsed = sqlparse.parse(check.draft)
    assert parsed.ok and parsed.sources, check.draft
    assert "{{schema_name}}" in check.draft and "{{table_name}}" in check.draft, check.draft
    assert "'acct'" not in check.proposal and "'t_" not in check.proposal, "点名的对象写成参数,不写成字面量"
    assert [p.rsplit(":", 1)[0] + ":" for p in check.params] == list(NAMED_PARAMS), check.params
    assert check.params[0].endswith(":acct") and check.params[1].split(":")[-1].startswith("t_"), "示例取自问题原文"


def test_the_privilege_draft_writes_the_role_as_a_parameter_and_only_lists_readable_relations():
    check = _check("privilege", PRIVILEGE_Q)
    assert "'{{role_name}}'" in check.draft and "rpt_user" not in check.draft and "rpt_user" not in check.proposal
    assert check.params == ("role_name:String:要核对权限的角色名:rpt_user",)
    assert "c.relkind IN ('r', 'v', 'm', 'f')" in check.proposal, check.proposal
    assert "'p'" not in check.proposal, "openGauss 5.0.3 的分区表 relkind 也是 'r',没有 'p'"


@pytest.mark.parametrize("kind", sorted(must_check.DRAFTS))
def test_proposal_sql_passes_the_local_checks_with_or_without_a_named_object(kind):
    for name, constraint, role in (("acct.t_x", "", "rpt_user"), ("", "t_voucher_pkey", ""), ("", "", "")):
        draft, proposal = must_check.drafts(kind, name, constraint, role)
        params = must_check.draft_params(proposal, name, role, constraint)
        assert _problems(proposal, params) == [], (kind, name, constraint, proposal)
        assert not re.search(r"relkind[^;]*'p'", proposal), proposal
        assert _unknown_columns(proposal) == [], (kind, proposal)
        assert sqlparse.parse(draft).ok and "[[" not in draft + proposal, draft


def test_draft_filters_that_registered_entries_hard_code_are_kept_out_of_the_search_but_reach_the_proposal():
    _search, proposal = must_check.drafts("trigger", "acct.t_x")
    assert "NOT t.tgisinternal" in proposal and "tgisinternal" not in _search
    search, proposal = must_check.drafts("fk_index", "acct.t_x")
    assert "i.indisvalid AND i.indpred IS NULL" in proposal and "indisvalid" not in search
    assert "pn.nspname = '{{schema_name}}' AND p.relname = '{{table_name}}'" in search, "按父表过滤"


@pytest.mark.parametrize("kind,entry,argv", [
    ("global_index", "global_index", ("8031", "--param", "schema_name=acct", "--param", "table_name=t_trade")),
    ("fk_index", "fk_index", ("8032", "--param", "schema_name=acct", "--param", "table_name=t_customer")),
])
def test_entries_registered_for_the_same_gap_run_inside_triage(registry_ops, kind, entry, argv):
    check = _check(kind)
    found = _found(registry_ops, check, entry)
    top = found["candidates"][0]
    assert (top["id"], top["verdict"], top["covered"]) == (EXT[entry]["id"], "direct", True), found["candidates"][:2]
    assert tmc_run.pick_entry(found, must_check.qualified_name(check.need), "orderdb", check.role) == \
        ("gaussdb-whitelist", "run", "--id") + argv


def test_the_proposal_offered_after_a_failed_lookup_is_the_refined_sql_with_its_parameters_declared():
    check = _check("privilege", PRIVILEGE_Q)
    found = {"candidates": [], "next": match.next_step([], [], True), "propose_template": cmds.propose_template(check.draft)}
    runner = tmc_run.Runner(collect=lambda *a: 0, search=lambda need, cap, draft="": found,
                            plan_branch=lambda sid, cap: (0, ""), render_left=lambda: 150.0, env={})
    text = runner.run([check]).text
    assert "propose --session" in text, text
    body = json.loads(re.search(r"<<'JSON'\n(.*?)\nJSON", text, re.S).group(1))
    assert body["sql"] == check.proposal and "role_name:String:要核对权限的角色名:rpt_user" in body["params"], body
    assert _problems(body["sql"], body["params"]) == [], body


def test_a_proposal_template_from_another_draft_is_left_alone():
    check = _check("dup_key")
    other = cmds.propose_template("SELECT sequence_name FROM information_schema.sequences LIMIT 20")
    assert tmc_run.with_proposal({"propose_template": other}, check) == {"propose_template": other}


def test_a_keyword_only_search_no_longer_asks_to_search_again_with_a_draft():
    step = match.next_step([], [], False)
    assert "再检索" not in step and "补上草稿" not in step, step
    assert "show" in step and "基于现有证据作答" in step, step


def test_triage_session_runs_the_registered_global_index_entry_with_the_draft(tmp_path, monkeypatch, capsys,
                                                                                registry_ops):
    """SKILL.md 原样写法:diagnose.py triage --session <句柄> --query-stdin(api 会话);检索用真实匹配器的结果,
    执行(record)换成记下参数的假函数。"""
    from common.triage import follow_read
    cli, logins = _env(tmp_path, monkeypatch)
    monkeypatch.delenv("GSDB_MUST_CHECK", raising=False)
    monkeypatch.setattr(cli, "_lookup_allowed", lambda: True)
    searches, runs = [], []

    def search(skills_dir, session_, ledger_path, need, timeout, run=None, draft=""):
        searches.append((session_, need, draft))
        return _found(registry_ops, must_check.Check("global_index", "", (), need, draft), "global_index")

    def collect(argv, **_kw):
        runs.append(tuple(argv))
        print("已记入台账 1 条（E6），来源 gaussdb-whitelist run：\n- [E6] acct.t_trade 的 idx_trade_no indisusable = f\n",
              end="")
        return 0
    monkeypatch.setattr(cli.tmc_run, "search", search)
    monkeypatch.setattr(follow_read, "collect", collect)
    handle = session.save(Connection(name="api", type="gaussdb", host="grmp", port=5432, database="orderdb", user="u",
                                     driver="grmp", data_ip="10.0.0.9"))
    monkeypatch.setattr("sys.stdin", io.StringIO(QUESTIONS["global_index"]))
    code = cli.main(["triage", "--session", handle, "--query-stdin"])
    out = capsys.readouterr().out
    assert code == 0 and logins == [], out[-600:]
    assert len(searches) == 1 and searches[0][0] == handle and "{{table_name}}" in searches[0][2], searches
    assert runs[:1] == [("--", "gaussdb-whitelist", "run", "--id", "8031", "--param", "schema_name=acct",
                         "--param", "table_name=t_trade")], runs
    assert "执行 #8031" in out and tmc_run.NO_ENTRY not in out
