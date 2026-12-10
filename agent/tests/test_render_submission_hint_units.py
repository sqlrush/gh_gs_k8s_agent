"""首诊与 plan-branch 回包里总带一条照抄即可执行的 render 提交块。

模型拿不到提交格式时会反复去试 `diagnose.py render --help`(带管道被工具层拒、不带管道被台账核对拒);
plan-branch 说「下一步直接 render」而处置候选为空时,模型不知道 candidate_id 填什么,只好去翻源码。
现在首诊摘要和 plan-branch 回包末尾都给出提交块:render 命令(台账、会话已填好)+ 判断 JSON + 结束标记,
没有候选或处置编号时写清三种交法;`render --help` 也写明判断 JSON 的格式。
"""
import json
import pathlib
from dataclasses import replace

import pytest

from common.evidence import EvidenceItem, load_ledger, save_ledger
from common.evidence.ledger import from_triage_pack
from common.evidence.submission import prepare_submission
from common.triage import summary
from common.triage.candidates import action_candidates
from test_triage_running_sql_units import IO_QUERY, NOISE, _export, _triage  # noqa: E402
from test_wp5_memory_diagnose_cli_units import _load_diagnose_module, _make_ledger  # noqa: E402

LEDGER = "/data/gdaa/evidence/10.0.0.9__coredb/20261209-004230-4656d2667456.json"
SORT_PLAN = ("本次语句 SELECT t.txn_id, a.cust_name FROM acct.t_ledger_entry t JOIN acct.t_customer a ON a.acct_no = t.acct_no "
             "WHERE t.branch_no = '0310' ORDER BY t.amount DESC。估算执行计划：Sort  (cost=4265180.89..4265188.14 rows=2900)\n"
             "  Sort Key: t.amount DESC\n  ->  Nested Loop\n        ->  Bitmap Heap Scan on t_ledger_entry t\n"
             "        ->  Index Scan using uk_account_acct_no on t_customer a。已核对索引目录：CREATE INDEX idx_acct_txn_branch_date "
             "ON acct.t_ledger_entry USING btree (branch_no, txn_date)")


def _block(text, ledger=LEDGER, session="qmxfmexw4xu6", script=""):
    """取出提交块:render 命令、判断 JSON、结束标记三行连在一起。"""
    lines = text.rstrip("\n").split("\n")
    command = summary.render_command(ledger, session, script)
    start = lines.index(command)
    assert lines[start + 2] == "JSON", lines[start:]
    return lines[:start], json.loads(lines[start + 1])


def test_render_command_is_the_documented_heredoc_form():
    assert summary.render_command(LEDGER, "h1") == (
        "python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py render --session h1 --ledger %s "
        "--judgment=- <<'JSON'" % LEDGER)
    script = "/data/config/opencode/skills/gaussdb-diagnose/scripts/diagnose.py"
    assert summary.render_command(LEDGER, "h1", script) == (
        "python3 %s render --session h1 --ledger %s --judgment=- <<'JSON'" % (script, LEDGER))


def test_triage_with_the_script_path_writes_it_in_the_block(tmp_path):
    _, result = _triage(tmp_path, [[*NOISE, _export(622)], [_export(623)], [_export(624)]])
    script = "/data/config/opencode/skills/gaussdb-diagnose/scripts/diagnose.py"
    out = summary.render_triage_stdout(result, LEDGER, session_handle="h", script_path=script)
    assert "GSDB_" not in out and len(out.encode("utf-8")) <= summary.MAX_SUMMARY_BYTES
    _block(out, session="h", script=script)


def test_triage_with_a_candidate_ends_with_a_block_that_can_be_copied(tmp_path):
    _, result = _triage(tmp_path, [[*NOISE, _export(622)], [_export(623)], [_export(624, event="BufFileWrite")]])
    out = summary.render_triage_stdout(result, LEDGER, session_handle="qmxfmexw4xu6")
    assert len(out.encode("utf-8")) <= summary.MAX_SUMMARY_BYTES
    assert out.rstrip("\n").split("\n")[-1] == "JSON"                    # 结束标记单独占最后一行
    before, sample = _block(out)
    assert before[-1].startswith("判断模板")
    candidate = result.candidate_causes[0]["candidate_id"]
    assert sample["status"] == "confirmed" and sample["root_causes"][0]["candidate_id"] == candidate
    assert sample["actions"] == [{"root_cause_id": "RC1", "candidate_id": "A-%s-APP" % candidate}]
    assert summary.no_candidate_hint(LEDGER, "qmxfmexw4xu6") not in out and "本次还没有可选的根因" not in out


@pytest.mark.parametrize("query", ["监控告警 CPU 使用率持续偏高，耗时最长的那条查询要不要先停掉？", IO_QUERY])
def test_triage_without_candidates_says_how_to_submit(tmp_path, query):
    _, result = _triage(tmp_path, [NOISE], query=query)
    assert not result.candidate_causes
    out = summary.render_triage_stdout(result, LEDGER, session_handle="qmxfmexw4xu6")
    assert len(out.encode("utf-8")) <= summary.MAX_SUMMARY_BYTES
    before, sample = _block(out)
    assert sample == {"status": "inconclusive"}
    hint = next(line for line in before if line.startswith("本次还没有可选的根因"))
    assert hint in (summary.no_candidate_hint(LEDGER, "qmxfmexw4xu6"),
                    summary.no_candidate_hint(LEDGER, "qmxfmexw4xu6", sql=False))
    for word in ("confirmed", "potential", "evidence_ids", "missing", "actions 可为 []", "inconclusive"):
        assert word in hint


def test_the_no_candidate_hint_gives_a_plan_branch_command_only_when_there_is_a_statement():
    """有语句实测时给一条照抄可执行的 plan-branch 命令(句柄、台账已填好,只留语句号);没有时不提 plan-branch。"""
    command = summary.plan_branch_command(LEDGER, "h1")
    assert command == ("python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py plan-branch --session h1 "
                       "--ledger %s <sql_id>" % LEDGER)
    assert command in summary.no_candidate_hint(LEDGER, "h1")
    script = "/data/config/opencode/skills/gaussdb-diagnose/scripts/diagnose.py"
    assert "python3 %s plan-branch --session h1 --ledger %s <sql_id>" % (script, LEDGER) in summary.no_candidate_hint(
        LEDGER, "h1", script)
    plain = summary.no_candidate_hint(LEDGER, "h1", sql=False)
    assert "plan-branch" not in plain and "confirmed" in plain and "inconclusive" in plain


def test_the_block_survives_when_the_summary_has_to_be_cut(tmp_path):
    _, result = _triage(tmp_path, [[*NOISE, _export(622)], [_export(623)], [_export(624)]])
    long = "/data/gdaa/evidence/" + "x" * 300 + "/20261209-004230-4656d2667456.json"
    out = summary.render_triage_stdout(result, long, session_handle="h", max_bytes=1200)
    assert len(out.encode("utf-8")) <= 1200
    _block(out, ledger=long, session="h")


def _plan_branch(tmp_path, monkeypatch, capsys, plan, query, **fields):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    cli = _load_diagnose_module()
    ledger = replace(_make_ledger(), items=(plan,), eval_window={}, query_text=query, **fields)
    path = str(save_ledger(ledger))
    monkeypatch.setattr(cli.subprocess, "run", lambda command: cli.subprocess.CompletedProcess(command, 0))
    assert cli.main(["plan-branch", "--session", "h9", "--sql-stdin", "--ledger", path]) == 0
    out = capsys.readouterr().out
    first, rest = out.split("\n", 1)
    command = "python3 %s render --session h9 --ledger %s --judgment=- <<'JSON'" % (cli.__file__, path)
    assert command in rest.split("\n")                       # 写本脚本的实际路径,与「查明细」同一写法
    return path, json.loads(first)["action_candidates"], rest.replace(command, summary.render_command(path, "h9"))


def test_plan_branch_without_actions_gives_a_block_that_passes_the_gate(tmp_path, monkeypatch, capsys):
    plan = EvidenceItem(id="E5", source="sqltune.plan", metric="observed_plan", summary=SORT_PLAN,
                        objects=("acct.t_customer", "acct.t_ledger_entry"))
    path, choices, rest = _plan_branch(tmp_path, monkeypatch, capsys, plan, "这张报表为什么慢")
    assert choices == []
    before, sample = _block(rest, ledger=path, session="h9")
    # 问题没点名这条查询:计划只能证明它要排序,量级和时间对不上所问现象,确证交上去会被退回 —— 样例按潜在根因写
    assert sample["status"] == "potential" and sample["actions"] == []
    assert [r["candidate_id"] for r in sample["root_causes"]] == ["E5"] and sample["root_causes"][0]["missing"]
    assert any("还确证不了" in line for line in before)
    assert any("E5" in line and "没有可选的处置编号" in line for line in before)
    assert prepare_submission(load_ledger(path), sample).result.ok


def test_plan_branch_with_an_action_fills_its_number(tmp_path, monkeypatch, capsys):
    plan = EvidenceItem(id="E7", source="sqltune.plan", metric="observed_plan", objects=("app.orders",),
                        summary="本次语句 select id from app.orders。估算执行计划：Seq Scan on orders。已核对索引目录。")
    path, choices, rest = _plan_branch(tmp_path, monkeypatch, capsys, plan, "查询变慢：select id from app.orders")
    (choice,) = choices
    before, sample = _block(rest, ledger=path, session="h9")
    assert sample["actions"] == [{"root_cause_id": "RC1", "candidate_id": choice["candidate_id"]}]
    assert not any("没有可选的处置编号" in line for line in before)
    assert prepare_submission(load_ledger(path), sample).result.ok


def test_plan_branch_without_any_candidate_says_how_to_submit(tmp_path, monkeypatch, capsys):
    plan = EvidenceItem(id="E5", source="sqltune.plan", metric="observed_plan", objects=("app.orders",),
                        summary="本次语句 select id from app.orders where id = 1。估算执行计划：Index Scan using pk on orders。")
    path, choices, rest = _plan_branch(tmp_path, monkeypatch, capsys, plan, "这条查询为什么慢")
    before, sample = _block(rest, ledger=path, session="h9")
    assert choices == [] and sample == {"status": "inconclusive"}
    assert any(line.startswith("本次还没有可选的根因") and " plan-branch --session h9 --ledger %s <sql_id>" % path in line
               for line in before)


def test_a_sample_the_gate_accepts_stays_confirmed(tmp_path):
    _, result = _triage(tmp_path, [[*NOISE, _export(622)], [_export(623)], [_export(624, event="BufFileWrite")]])
    ledger = from_triage_pack(result, query_text=IO_QUERY)
    before, sample = _block(summary.ledger_submission(ledger, LEDGER, "h", action_candidates(ledger)), session="h")
    assert sample["status"] == "confirmed" and sample["actions"]
    assert prepare_submission(ledger, sample).result.ok and not any("还确证不了" in line for line in before)


def test_render_help_documents_the_judgment_shapes(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    cli = _load_diagnose_module()
    with pytest.raises(SystemExit) as stop:
        cli.main(["render", "--help"])
    assert stop.value.code == 0
    text = capsys.readouterr().out
    for part in ("--judgment=- <<'JSON'", "confirmed", "potential", "inconclusive", "db_normal", "candidate_id",
                 "missing", "actions 交 []", "action_candidates"):
        assert part in text, part
    assert pathlib.Path(LEDGER).name not in text


def _triage_cli(tmp_path, monkeypatch, capsys, *argv):
    from test_compound_budget_units import LOCK_AND_QUERY, QUERY, Runner, _diagnose

    cli = _diagnose(tmp_path, monkeypatch)
    monkeypatch.setenv("GSDB_RENDER_CALL", "call-submission")
    monkeypatch.setattr(cli, "_resolve_runner_and_key", lambda *_a, **_kw: (Runner(LOCK_AND_QUERY), "inst", None))
    code = cli.main(["triage", "--query", QUERY, *argv])
    return cli, code, capsys.readouterr()


def test_the_triage_receipt_carries_the_same_submission_block_for_the_plugin(tmp_path, monkeypatch, capsys):
    """诊断轮插件把回执的 submission 原样附进「还没通过证据门」的提醒:必须与回包末尾的提交块逐字相同,台账路径同 ledger_file。"""
    cli, code, captured = _triage_cli(tmp_path, monkeypatch, capsys)
    assert code == 0
    human, marker, receipt = captured.out.partition("GSDB_TRIAGE_CLOCK ")
    clock = json.loads(receipt)
    block = clock["submission"]
    assert marker and human.endswith(block) and block.rstrip("\n").split("\n")[-1] == "JSON"
    assert pathlib.Path(clock["ledger_file"]).is_absolute()
    command = summary.render_command(clock["ledger_file"], clock["session"], cli.__file__)
    assert command in block.split("\n") and " --ledger %s " % clock["ledger_file"] in command
    assert command.startswith("python3 ") and command.endswith(" <<'JSON'")
    assert "GSDB_" not in block and len(block.strip()) <= 6000
    assert load_ledger(clock["ledger_file"]).ledger_id == clock["ledger_id"]


def test_a_malformed_relative_time_is_rejected_before_collecting(tmp_path, monkeypatch, capsys):
    _, code, captured = _triage_cli(tmp_path, monkeypatch, capsys, "--begin-time", "85x-ago")
    assert code == 2 and "--begin-time" in captured.err and "GSDB_TRIAGE_CLOCK" not in captured.out


# ---------------------------------------------------------------- 还有待跑的分支时不让照抄首诊模板

def test_a_pending_plan_branch_keeps_the_triage_template_from_saying_submit_as_is(tmp_path):
    """调度计划写着 B_SQL plan-branch、停止评估是 CONTINUE:首诊模板只含首诊候选,照抄就跳过了分支。
    标题改为先执行分支、用分支回包里的模板提交。"""
    from test_compound_budget_units import LOCK_AND_QUERY, QUERY, Runner
    from common.triage import pack as tpack

    result = tpack.collect_triage(Runner(LOCK_AND_QUERY), query_text=QUERY, kb_dir=tmp_path / "missing",
                                  detail_dir=tmp_path / "details")
    assert not result.stop_decision.should_stop and "B_SQL" in [b.id for b in result.dispatch_plan.branches]
    out = summary.render_triage_stdout(result, LEDGER, session_handle="h")
    assert "整段照抄执行即提交" not in out and "下一步直接 render" not in out
    assert summary.PLAN_PENDING_TITLE + "：" in out.split("\n")
    _block(out, session="h")                                   # 时限不够时仍可照抄的提交块照旧


def _detail_with(ledger_id, tmp_path, *branches):
    path = tmp_path / ("%s-inst.json" % ledger_id)
    path.write_text(json.dumps({"pack_id": ledger_id, "dispatch_plan": {"branches": [
        {"id": bid, "skill": skill} for bid, skill in branches]}}), encoding="utf-8")
    return str(path)


def test_plan_branch_says_to_collect_the_other_branches_first(tmp_path, monkeypatch, capsys):
    """首诊还派了变更追溯分支:plan-branch 回包的模板标题写先收齐它,不写「整段照抄执行即提交」。"""
    from common.evidence.ledger import BranchResult
    from common.triage import pending

    plan = EvidenceItem(id="E7", source="sqltune.plan", metric="observed_plan", objects=("app.orders",),
                        summary="本次语句 select id from app.orders。估算执行计划：Seq Scan on orders。已核对索引目录。")
    base = _make_ledger()
    detail = _detail_with(base.ledger_id, tmp_path, ("B_SQL", "gaussdb-sqltune"), ("B_CHANGE", "gaussdb-changes"))
    path, _choices, rest = _plan_branch(tmp_path, monkeypatch, capsys, plan, "查询变慢：select id from app.orders",
                                        pack_detail_file=detail)
    before, _sample = _block(rest, ledger=path, session="h9")
    assert "B_CHANGE" in before[-1] and "B_SQL" not in before[-1] and "整段照抄执行即提交" not in before[-1]
    merged = replace(load_ledger(path), branches=(BranchResult(branch_id="B_CHANGE", skill="gaussdb-changes"),))
    assert pending.other_branches(merged) == ()                # 回包已合入台账:不再要求收齐
    assert pending.other_branches(replace(merged, pack_detail_file=str(tmp_path / "other.json"))) == ()


def test_the_plan_brief_waits_for_the_other_branches():
    import importlib.util
    from types import SimpleNamespace

    path = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-sqltune/scripts/ledger_evidence.py"
    spec = importlib.util.spec_from_file_location("pending_plan_brief", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    evidence = SimpleNamespace(tables=[], sql="select id from app.orders", plan="Seq Scan on orders", analyzed=False,
                               indexes=[])
    tr = SimpleNamespace(evidence=evidence, verified_indexes=[], index_verify_note="")
    waiting = module.diagnostic_brief(tr, "E9", ("B_CHANGE",))
    assert "下一步直接 render" not in waiting and "B_CHANGE" in waiting and "收齐后再 render" in waiting
    assert "本次计划 [E9]" in waiting
    assert "下一步直接 render" in module.diagnostic_brief(tr, "E9")
