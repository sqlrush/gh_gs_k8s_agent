"""首诊内置必查的执行(v1.7.7,common/triage/must_check_run.py)。

都用假的 collect / search / plan_branch:不连库、不起子进程。真实执行路径在本机回放里验过(NR-01 plan-branch、
NR-02 procinfo、NR-05 vacuum、WL-03 health xact,见 v1.7.7 WP1 汇报)。"""
import json

from common.triage import budget as tbudget
from common.triage import must_check
from common.triage import must_check_run as run
from common.triage.summary import submission_block

NR05 = "跑批报错 ERROR:  Can't fit xid into page. relation \"pg_attribute\""
WLC02 = "orderdb 上按 trade_no 查 acct.t_trade 很慢，上午 DBA 做过分区维护，把老分区删掉了"
LEDGER = "/data/evidence/inst/L1.json"


def seed_block():
    return submission_block({"status": "potential", "root_causes": [{"evidence_ids": ["E13"]}]}, LEDGER, "h1",
                            script_path="/opt/skills/gaussdb-diagnose/scripts/diagnose.py",
                            title="按技能告警挑出的落点")


class Fake:
    def __init__(self, code=0, out="已记入台账 2 条（E13–E14），来源 gaussdb-vacuum：\n- [E13] 复制槽 s 的 catalog_xmin = 7017966380\n",
                 found=None, left=150.0, plan=(0, "")):
        self.code, self.out, self.found, self.left, self.plan = code, out, found, left, plan
        self.calls, self.searches, self.plans = [], [], []

    def collect(self, argv, budget_s, cap):
        self.calls.append((tuple(argv), cap))
        print(self.out, end="")
        return self.code

    def search(self, need, cap, draft=""):
        self.searches.append((need, cap))
        self.drafts = [*getattr(self, "drafts", []), draft]
        return self.found or {}

    def plan_branch(self, sid, cap):
        self.plans.append((sid, cap))
        return self.plan

    def runner(self, env=None):
        return run.Runner(collect=self.collect, search=self.search, plan_branch=self.plan_branch,
                          render_left=lambda: self.left, env=env or {})


def test_vacuum_check_runs_through_record_and_is_listed_before_the_submission():
    fake = Fake()
    outcome = fake.runner().run(must_check.plan(NR05))
    assert fake.calls == [(("gaussdb-vacuum",), tbudget.MUST_CHECK_STEP_S)]
    assert outcome.text.startswith(run.HEAD) and "$ record -- gaussdb-vacuum" in outcome.text
    assert "catalog_xmin = 7017966380" in outcome.text
    assert outcome.done == ("xid",) and outcome.executed == (("gaussdb-vacuum",),) and not outcome.skipped


def test_record_seed_block_is_split_off_and_offered_as_the_final_submission():
    fake = Fake(out="已记入台账 1 条（E13），来源 gaussdb-vacuum：\n- [E13] x = 1\n" + seed_block())
    outcome = fake.runner().run(must_check.plan(NR05))
    assert outcome.seeds == seed_block()
    assert "render" not in outcome.text and '"status":"potential"' not in outcome.text


def test_split_seeds_leaves_text_without_a_complete_block_alone():
    assert run.split_seeds("只有读数\n- [E1] x = 1\n") == ("只有读数\n- [E1] x = 1\n", "")
    broken = seed_block().replace("\nJSON\n", "\n")
    assert run.split_seeds(broken) == (broken, "")
    body, seed = run.split_seeds("前面\n" + seed_block() + "后面一行")
    assert body == "前面\n后面一行" and seed == seed_block()


def test_no_time_left_skips_every_check_and_says_why():
    fake = Fake(left=tbudget.MUST_CHECK_RESERVE_S + 2)
    outcome = fake.runner().run(must_check.plan(NR05))
    assert fake.calls == [] and outcome.done == () and outcome.executed == ()
    assert outcome.skipped == (run.SKIPPED % ("复制槽、最老事务与冻结水位", run.NO_TIME),)
    assert outcome.text.strip() == outcome.skipped[0]


def test_the_plugin_turn_deadline_also_limits_the_budget():
    now = 1_800_000_000.0
    far = {run.TURN_DEADLINE_ENV: str(int((now + 600) * 1000))}
    near = {run.TURN_DEADLINE_ENV: str(int((now + 90) * 1000))}
    assert run.total_budget(150.0, far, now) == tbudget.MUST_CHECK_BUDGET_S
    assert run.total_budget(150.0, near, now) == 30.0
    assert run.total_budget(150.0, {run.TURN_DEADLINE_ENV: str(int((now + 65) * 1000))}, now) == 0.0
    assert run.total_budget(80.0, {}, now) == 20.0
    for bad in ("", "abc", "-1", "12", "1e12"):
        assert run.turn_deadline_ms({run.TURN_DEADLINE_ENV: bad}) is None


def test_a_failed_check_keeps_its_output_and_is_named_as_not_done():
    fake = Fake(code=2, out="gaussdb-vacuum 执行失败：连接超时\n")
    outcome = fake.runner().run(must_check.plan(NR05))
    assert "连接超时" in outcome.text and outcome.done == ("xid",)
    assert outcome.skipped == (run.SKIPPED % ("复制槽、最老事务与冻结水位", run.FAILED),)


FOUND = {"candidates": [
    {"id": "9001", "verdict": "superset", "summary": {"params": []}},
    {"id": "8020", "verdict": "direct", "summary": {"params": [{"name": "sql_text", "required": True}]}},
    {"id": "8021", "verdict": "direct", "summary": {"params": [
        {"name": "dbName", "required": True}, {"name": "schema_name", "required": True},
        {"name": "table_name", "required": True}, {"name": "limit", "required": True},
        {"name": "verbose", "required": False}]}},
], "next": "用 run --id 执行"}


def test_lookup_searches_once_then_runs_the_first_direct_entry_whose_params_fill():
    fake = Fake(found=FOUND, out="已记入台账 1 条（E13），来源 gaussdb-whitelist run：\n- [E13] indisusable = f\n")
    outcome = fake.runner().run(must_check.plan(WLC02))
    assert len(fake.searches) == 1 and "indisusable" in fake.searches[0][0] and "acct.t_trade" in fake.searches[0][0]
    argv = ("gaussdb-whitelist", "run", "--id", "8021", "--param", "schema_name=acct", "--param", "table_name=t_trade",
            "--param", "limit=200")
    assert fake.calls[0][0] == argv and outcome.executed == (argv,)
    assert "执行 #8021" in outcome.text and outcome.done == ("global_index",)


def test_lookup_without_a_fillable_entry_runs_nothing_and_is_listed_as_not_done():
    fake = Fake(found={"candidates": FOUND["candidates"][:2], "next": "换个说法再检索"})
    outcome = fake.runner().run(must_check.plan(WLC02))
    assert fake.calls == [] and outcome.executed == ()
    assert run.NO_ENTRY in outcome.text and "换个说法再检索" in outcome.text
    assert outcome.skipped[0].endswith("（%s）" % run.NO_ENTRY)


def test_pick_entry_rejects_odd_ids_and_needs_the_qualified_name_for_table_params():
    odd = {"candidates": [{"id": "1;rm", "verdict": "direct", "summary": {"params": []}}]}
    assert run.pick_entry(odd, "a.b") is None
    assert run.pick_entry(FOUND, "") is None
    plain = {"candidates": [{"id": "77", "verdict": "direct", "summary": {"params": [{"name": "dbName", "required": True}]}}]}
    assert run.pick_entry(plain, "") == ("gaussdb-whitelist", "run", "--id", "77")


def test_plan_check_goes_through_plan_branch_and_its_new_template_becomes_the_seed():
    out = "计划分支：语句 2918406613 的执行计划已记入台账（E9–E12）\n" + seed_block()
    fake = Fake(plan=(0, out))
    check = must_check.Check("plan", "语句 2918406613 的执行计划与执行历史", ("gaussdb-sqltune", "2918406613"))
    outcome = fake.runner().run([check])
    assert fake.plans == [("2918406613", tbudget.MUST_CHECK_STEP_S)] and fake.calls == []
    assert "$ plan-branch 2918406613" in outcome.text and outcome.seeds == seed_block()
    assert outcome.executed == (("gaussdb-sqltune", "2918406613"),)


def test_long_output_is_cut_at_a_line_with_a_pointer_to_detail():
    fake = Fake(out="".join("- [E%d] 某对象的读数 = %d\n" % (i, i) for i in range(400)))
    outcome = fake.runner().run(must_check.plan(NR05))
    assert len(outcome.text) < run.MAX_OUTPUT_CHARS + 200 and "diagnose.py detail" in outcome.text
    assert all(line.startswith(("- [E", "$ record", run.HEAD, "…")) for line in outcome.text.strip().split("\n"))


def test_drop_executed_removes_the_same_record_hint_and_its_lead_in():
    hint = "先照抄执行下面的 record 补实测："
    cmd = lambda argv: "python3 d.py record --session h --ledger %s -- %s" % (LEDGER, " ".join(argv))  # noqa: E731
    stdout = "摘要\n%s\n%s\n提交块\n" % (hint, cmd(("gaussdb-vacuum",)))
    assert run.drop_executed(stdout, [("gaussdb-vacuum",)], cmd, hint) == "摘要\n提交块\n"
    two = "摘要\n%s\n%s\n%s\n" % (hint, cmd(("gaussdb-vacuum",)), cmd(("gaussdb-health",)))
    assert run.drop_executed(two, [("gaussdb-vacuum",)], cmd, hint) == "摘要\n%s\n%s\n" % (hint, cmd(("gaussdb-health",)))
    assert run.drop_executed(stdout, [], cmd, hint) == stdout


def test_compose_inserts_before_the_submission_and_can_swap_it():
    sub = "判断模板：\nrender\n{}\nJSON\n"
    stdout = "摘要\n" + sub
    assert run.compose(stdout, sub, "", sub) == stdout
    assert run.compose(stdout, sub, "必查\n", sub) == "摘要\n必查\n" + sub
    assert run.compose(stdout, sub, "必查\n", "新模板\n") == "摘要\n必查\n新模板\n"
    assert run.compose("没有提交块", sub, "必查\n", sub) == "没有提交块\n必查\n"


def test_skipped_items_are_merged_into_the_ledger_without_duplicates():
    from common.evidence.ledger import EvidenceLedger
    ledger = EvidenceLedger("L1", "inst", "", skipped_items=("旧的",))
    note = run.SKIPPED % ("x", run.NO_TIME)
    merged = run.skipped_items(run.skipped_items(ledger, [note]), [note])
    assert merged.skipped_items == ("旧的", note) and ledger.skipped_items == ("旧的",)
    assert json.dumps(run.describe(run.Outcome("", ("xid",), skipped=(note,))), ensure_ascii=False)
