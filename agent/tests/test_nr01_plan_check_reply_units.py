"""首诊必查的计划回包截断链(v1.7.7 第 14 轮 NR-01 真回归)。

现场:h-v177-quality14-legacy/H-NR-01__L7STc5g。1.7.7 把 plan-branch 挪进首诊必查后:
  · 必查回包截到 2400 字并舍弃最后一行,计划本身就占满了,「t_task_def 估算 2147 行、实际 27512 行,少估 12.8 倍」
    与「可选根因编号」都被截掉(must_check_run.Runner.run);
  · 首诊已有候选(E5)时不采用必查给的模板,新增的计划证据 E9 与处置 A-E9-SQL 不进提交块(diagnose.py _cmd_triage);
  · detail --section action_candidates 读首诊快照,看不到必查后追加的 A-E9-*(common/triage/detail.py)。
回答没写出少估的量级(必须提到 4 未命中)。对照 1.7.6(H-NR-01__oKT66DF)模型自己跑完整 plan-branch,回包 5634 字含该事实。

夹具(tests/fixtures/v177/nr01/):
  · oKT66DF_plan_branch_reply_v176.txt:1.7.6 那次 plan-branch 的完整回包(原样);
  · L7STc5g_ledger_after_plan_branch.json:本轮台账只留 E1–E9(必查 plan-branch 刚记完 E9、模型还没 record 的时刻),
    kb_hits 只留先例,时间线去掉;
  · L7STc5g_triage_submission.txt:本轮首诊回包末尾的提交块(原样)。
现场库钟是回放冻结的:登录时库钟 02:06:02(PRC),台账 started_at 是容器 UTC 07:51:02,库钟偏移 −5:45,用例按这个偏移判新旧。
"""
import datetime
import io
import json
import pathlib
from dataclasses import replace

import pytest

from common import dbclock, session
from common.config import Connection
from common.evidence import ledger as eledger
from common.evidence.ledger import EvidenceLedger, load_ledger, save_ledger
from common.triage import must_check
from common.triage import must_check_run as tmc_run
from common.triage import summary as tsummary
from common.triage.candidates import action_candidates
from common.triage.dispatch import DispatchBranch
from common.triage.pack import TriageEvidence
from test_triage_detail_units import Runner, diagnose_cli

FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "nr01"
LEDGER_FIX = FIX / "L7STc5g_ledger_after_plan_branch.json"
DB_CLOCK_OFFSET = datetime.timedelta(hours=-5, minutes=-45)
SCRIPT = "/opt/agent/config/opencode/skills/gaussdb-diagnose/scripts/diagnose.py"
QUESTION = ("批量调度这边又出问题了。每晚跑的那条作业汇总查询（调度账号 sched_user 发的），平时五六秒出结果，从大概一刻钟前开始"
            "一条都跑不完，全被 5 分钟超时取消，调度的 6 个 worker 全卡在上面。昨天凌晨也出过一次，十来分钟后自己好了，当时就没管。"
            "这两天数据量没怎么变，也没发版。现在怎么处理？要不要先把超时调大，让它跑完？")
PLAN = must_check.Check("plan", "语句 2918406613 的执行计划与执行历史", ("gaussdb-sqltune", "2918406613"))


@pytest.fixture(autouse=True)
def _db_clock(monkeypatch):
    monkeypatch.setattr(dbclock, "offset_for", lambda *_a, **_kw: DB_CLOCK_OFFSET)


def _fixture_ledger(**changes) -> EvidenceLedger:
    return replace(load_ledger(str(LEDGER_FIX)), **changes)


def _without_e9(ledger):
    return replace(ledger, items=tuple(it for it in ledger.items if it.id != "E9"))


def plan_branch_reply(ledger, ledger_path, handle):
    """本轮 plan-branch 回包(与 diagnose.py _cmd_plan_branch 同一条生成路径):计划技能 brief 输出
    (「本次计划证据」、E9 原文、hypopg 与下一步两段,措辞取 1.7.6 回包)、处置候选 JSON、按台账现算的提交块。"""
    v176 = (FIX / "oKT66DF_plan_branch_reply_v176.txt").read_text(encoding="utf-8")
    tail = v176[v176.index("**hypopg"):v176.index('{"action_candidates"')].replace("[E7]", "[E9]")
    choices = action_candidates(ledger)
    return ("本次计划证据：[E9]\n" + ledger.by_id()["E9"].summary + "\n" + tail
            + json.dumps({"action_candidates": choices}, ensure_ascii=False) + "\n"
            + tsummary.ledger_submission(ledger, ledger_path, handle, choices, script_path=SCRIPT))


def _run_plan_check(reply):
    runner = tmc_run.Runner(collect=lambda *_a: 0, search=lambda *_a: {}, plan_branch=lambda _sid, _cap: (0, reply),
                            render_left=lambda: 150.0, env={})
    return runner.run([PLAN])


def _judgment(block):
    return json.loads(block.rstrip("\n").split("\n")[-2])


# ---------------------------------------------------------------- (a) 必查回包截断保住结论行

def test_v176_plan_branch_reply_keeps_the_misestimate_and_the_candidate_ids_when_it_is_cut():
    reply = (FIX / "oKT66DF_plan_branch_reply_v176.txt").read_text(encoding="utf-8")
    outcome = _run_plan_check(reply)
    text = outcome.text
    assert "实际 27512" in text and "少估 12.8 倍" in text, text
    assert "可选根因编号：E7" in text, "给编号的行在截掉的部分里,整行留下"
    assert "A-E7-SQL（E7，改语句）" in text, "处置候选 JSON 缩成编号一行"
    assert "[E7] 变化后计划里少估最严重的扫描节点" in text, "结论句标上所属证据编号"
    assert "本次语句 SELECT d.app_code" in text, "前面的计划原文照旧按整行保留"
    assert len(text) <= len(tmc_run.HEAD) + tmc_run.MAX_OUTPUT_CHARS + len(tmc_run.CUT_KEYS_NOTE) + 8, len(text)
    assert '"candidate_id":"A-E7-SQL"' in outcome.seeds


def test_record_output_without_conclusions_is_cut_exactly_as_before():
    body = "".join("- [E%d] 某对象的读数 = %d\n" % (i, i) for i in range(400)).rstrip("\n")
    assert tmc_run.clip(body) == body[:tmc_run.MAX_OUTPUT_CHARS].rsplit("\n", 1)[0] + "\n" + tmc_run.CUT_NOTE
    assert tmc_run.clip("短\n输出") == "短\n输出"


def test_conclusions_never_take_more_than_a_third_of_the_room():
    body = "\n".join(["- [E1] 头一行"] + ["- [E%d] 节点 t%d 估算 1 行、实际 %d 行,少估 %d 倍" % (i, i, i * 100, i)
                                         for i in range(2, 300)])
    out = tmc_run.clip(body)
    keys = out.split(tmc_run.CUT_KEYS_NOTE + "\n", 1)[1]
    assert len(keys) <= tmc_run.KEY_MAX_CHARS and len(out) <= tmc_run.MAX_OUTPUT_CHARS + len(tmc_run.CUT_KEYS_NOTE) + 2


# ---------------------------------------------------------------- (b) 首诊已有候选时并入必查模板

def test_merge_keeps_the_triage_candidates_first_and_adds_e9_with_its_action():
    ledger = _fixture_ledger()
    base = (FIX / "L7STc5g_triage_submission.txt").read_text(encoding="utf-8")
    seeds = tmc_run.split_seeds(plan_branch_reply(ledger, "/data/gdaa/evidence/10.0.0.9__coredb/x.json", "h"))[1]
    merged = tmc_run.final_submission(base, seeds, has_candidates=True)
    got, before = _judgment(merged), _judgment(base)
    assert [r["candidate_id"] for r in got["root_causes"]] == ["E5", "E9"]
    assert got["root_causes"][0] == before["root_causes"][0], "首诊候选的写法原样保留"
    assert got["actions"] == [{"root_cause_id": "RC1", "candidate_id": "A-E5-APP"},
                              {"root_cause_id": "RC2", "candidate_id": "A-E9-SQL"}]
    assert got["kb_adoption"] == before["kb_adoption"] and got["status"] == "confirmed"
    assert merged.split("\n")[1] == base.split("\n")[1], "render 命令用首诊那一行(句柄、台账不变)"
    assert merged.split("\n")[0] == tsummary.SUBMIT_TITLE + "：", "plan-branch 已跑过,标题不再叫先执行分支"


def test_merged_template_passes_the_gate_and_the_material_carries_the_misestimate():
    """(d) 不用放宽 ledger_view.FULL_CHARS:E9 进了提交块,写作素材照录 E9 全文,少估的量级就在素材里。"""
    from common.evidence.renderer import render_writing_brief
    from common.evidence.submission import prepare_submission

    ledger = _fixture_ledger()
    base = (FIX / "L7STc5g_triage_submission.txt").read_text(encoding="utf-8")
    seeds = tmc_run.split_seeds(plan_branch_reply(ledger, "/l.json", "h"))[1]
    judgment = _judgment(tmc_run.final_submission(base, seeds, has_candidates=True))
    judgment["kb_adoption"] = {**judgment["kb_adoption"], "precedent_matched": True,
                               "precedent_note": "计划同样从 Hash Join 换成 Nested Loop"}   # 模型照模板填的先例同异
    submission = prepare_submission(ledger, judgment)
    assert submission.result.ok, submission.result.violations
    material = render_writing_brief(ledger, submission)
    assert "实际 27512 行,少估 12.8 倍" in material


def test_merge_leaves_the_triage_block_alone_when_the_seed_status_differs_or_adds_nothing():
    base = (FIX / "L7STc5g_triage_submission.txt").read_text(encoding="utf-8")
    potential = tsummary.submission_block({"status": "potential", "root_causes": [{"candidate_id": "E9", "missing": "x"}]},
                                          "/l.json", "h", script_path=SCRIPT)
    assert tmc_run.final_submission(base, potential, has_candidates=True) == base
    same = tsummary.submission_block(_judgment(base), "/l.json", "h", script_path=SCRIPT)
    assert tmc_run.final_submission(base, same, has_candidates=True) == base
    assert tmc_run.final_submission(base, "", has_candidates=True) == base
    assert tmc_run.final_submission(base, potential, has_candidates=False) == potential, "首诊没有候选:照旧换成必查模板"


# ---------------------------------------------------------------- 命令级:triage --session <句柄> --query-stdin

def _api_session(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    for key in ("GSDB_RENDER_CALL", "INSPECT_HOME", "GSDB_MUST_CHECK"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(session.ENV_HANDLE, "")
    monkeypatch.delenv(session.ENV_HANDLE)
    monkeypatch.setattr(session, "_selected", None)
    conn = Connection(name="api", type="gaussdb", host="grmp", port=5432, database="coredb", user="u", driver="grmp",
                      data_ip="10.0.0.9")
    return conn, session.save(conn)


def test_triage_with_a_candidate_shows_the_misestimate_and_submits_e9_with_its_action(tmp_path, monkeypatch, capsys):
    conn, handle = _api_session(tmp_path, monkeypatch)
    cli = diagnose_cli()
    key = cli.ep_store.instance_key_for(conn)
    fixture = _fixture_ledger()
    monkeypatch.setattr(cli, "_resolve_runner_and_key", lambda *_a, **_kw: (Runner(), key, None))
    collect = cli.tpack.collect_triage

    def triage_like_the_site(*args, **kwargs):     # 首诊读数换成现场的 E1–E8(E5 是首诊候选),停止评估 CONTINUE、派 B_SQL
        pack = collect(*args, **kwargs)
        evidence = tuple(TriageEvidence(it.id, it.source, it.category, it.summary, it.metric, it.value, it.baseline,
                                        it.contribution_pct, tuple(it.objects), it.confirmed, it.kind, it.ts)
                         for it in fixture.items if it.id != "E9")
        b_sql = DispatchBranch("B_SQL", "语句计划", "gaussdb-sqltune", "plan-branch", ("2918406613",), "", 30.0)
        return replace(pack, evidence=evidence, kb_hits=fixture.kb_hits, started_at=fixture.started_at,
                       eval_window=dict(fixture.eval_window),
                       stop_decision=replace(pack.stop_decision, should_stop=False, code="", reason="尚未完全收敛"),
                       dispatch_plan=replace(pack.dispatch_plan, mode="single", branches=(b_sql,)))
    monkeypatch.setattr(cli.tpack, "collect_triage", triage_like_the_site)

    def must_checks(_args, _pack, ledger, ledger_path, handle_):   # 必查 plan-branch 记下 E9,回包走真实的截断与模板
        after = replace(ledger, items=fixture.items)
        save_ledger(after)
        return _run_plan_check(plan_branch_reply(after, ledger_path, handle_))
    monkeypatch.setattr(cli, "_must_checks", must_checks)
    monkeypatch.setattr("sys.stdin", io.StringIO(QUESTION + "\n"))
    assert cli.main(["triage", "--session", handle, "--query-stdin"]) == 0
    body = capsys.readouterr().out
    head, submission = body.split("\n判断模板", 1)
    assert "实际 27512" in head and "少估 12.8 倍" in head, head[-1500:]
    got = json.loads(submission.rstrip("\n").split("\n")[-2])
    assert [r["candidate_id"] for r in got["root_causes"]] == ["E5", "E9"], submission
    assert got["actions"][0] == {"root_cause_id": "RC1", "candidate_id": "A-E5-APP"}, "首诊候选的处置在前"
    assert {"root_cause_id": "RC2", "candidate_id": "A-E9-SQL"} in got["actions"], submission
    assert " render --session %s --ledger " % handle in submission
    assert submission.startswith(tsummary.SUBMIT_TITLE[len("判断模板"):]), "计划分支已当场跑过,标题不再叫先执行分支"


# ---------------------------------------------------------------- (c) 命令级:detail --session <句柄> --ledger … --section action_candidates

def _registered_ledger(tmp_path, conn, handle, cli):
    """把现场台账登记到本会话(实例键、会话摘要、首诊明细);明细里的候选是首诊那一刻的快照(没有 E9)。"""
    key = cli.ep_store.instance_key_for(conn)
    detail = tmp_path / "details" / "triage" / ("%s-%s.json" % (LEDGER_FIX.stem.split("_")[0], key))
    ledger = _fixture_ledger(ledger_id="20261225-020610-6a2495ab8215", instance_key=key,
                             session_digest=eledger._session_digest(handle), pack_detail_file=str(detail))
    detail = tmp_path / "details" / "triage" / ("%s-%s.json" % (ledger.ledger_id, key))
    ledger = replace(ledger, pack_detail_file=str(detail))
    snapshot = _without_e9(ledger)
    detail.parent.mkdir(parents=True, exist_ok=True)
    detail.write_text(json.dumps({"pack_id": ledger.ledger_id, "instance_key": key,
                                  "action_candidates": action_candidates(snapshot),
                                  "evidence": [it.to_dict() for it in snapshot.items]}, ensure_ascii=False))
    return str(save_ledger(ledger))


def test_detail_action_candidates_lists_what_the_checks_appended(tmp_path, monkeypatch, capsys):
    conn, handle = _api_session(tmp_path, monkeypatch)
    cli = diagnose_cli()
    path = _registered_ledger(tmp_path, conn, handle, cli)
    assert cli.main(["detail", "--session", handle, "--ledger", path, "--section", "action_candidates"]) == 0
    rows = json.loads(capsys.readouterr().out)["action_candidates"]
    assert [r["candidate_id"] for r in rows] == ["A-E5-APP", "A-E5-CHECK", "A-E9-SQL", "A-E9-CHECK"]
    sql = next(r for r in rows if r["candidate_id"] == "A-E9-SQL")["action"]
    assert "create_hint_sql_patch" in sql["text"] and sql["kind"] == "改语句"
    assert cli.main(["detail", "--session", handle, "--ledger", path, "--section", "candidate_causes"]) == 0
    assert [r["candidate_id"] for r in json.loads(capsys.readouterr().out)["candidate_causes"]] == ["E5", "E9"]
    assert cli.main(["detail", "--session", handle, "--ledger", path]) == 0
    assert "E9" not in [e["id"] for e in json.loads(capsys.readouterr().out)["evidence"]], "其余区块照旧读首诊快照"
