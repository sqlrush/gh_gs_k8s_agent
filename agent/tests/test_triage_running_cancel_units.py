"""仍在执行、狂吃磁盘读写的长语句:止血候选与运行态计划证据。

首诊原先只给 P2「复查此刻的执行计划」,没有 P0「确认可中断后取消该语句(需人工执行)」;
模型自己跑 explain.py --pid 拿到的计划不进台账,第一次交的「无索引支撑的大排序、排序写临时文件」被证据门以
「实测证据没有支持该机制：无索引」退回。现在首诊在时限内取这条语句的运行态计划与涉及表的索引目录记成证据,
处置给 P0 取消(应用侧确认后执行、待审批)、P2 复查,计划里有大排序时再给 P1 分批改写。
"""
import pytest

from common.evidence import action_policy
from common.evidence.ledger import from_triage_pack
from common.evidence.renderer import render_writing_brief
from common.evidence.schema import ActionItem
from common.evidence.submission import prepare_submission
from common.triage import pack, running_sql, runtime_plan, summary
from common.triage.candidates import action_candidates
from test_triage_running_sql_units import IO_QUERY, NOISE, PID, SID, _export, _row  # noqa: E402

PLAN = ["Sort  (cost=131218381.29..131816978.65 rows=239438945 width=358)",
        "  Sort Key: to_acct, trans_time",
        "  ->  Partition Iterator  (cost=0.00..19328460.24 rows=239438945 width=358)",
        "        Iterations: 6",
        "        ->  Partitioned Seq Scan on t_remit  (cost=0.00..19328460.24 rows=239438945 width=358)",
        "              Filter: ((trans_time >= '2026-06-01 00:00:00'::timestamp without time zone) "
        "AND (trans_time < '2026-12-01 00:00:00'::timestamp without time zone))",
        "              Selected Partitions:  31..36"]
KERNEL = [{"item": "version", "detail": "GaussDB Kernel 505.2.1.SPC0800"},
          {"item": "func:gs_get_explain", "detail": "bigint"}]
INDEXES = [{"schema_name": "trade", "table_name": "t_remit", "index_name": "pk_t_remit",
            "index_def": "CREATE UNIQUE INDEX pk_t_remit ON trade.t_remit USING btree (transfer_id)"},
           {"schema_name": "trade", "table_name": "t_remit", "index_name": "idx_transfer_time",
            "index_def": "CREATE INDEX idx_transfer_time ON trade.t_remit USING btree (trans_time) LOCAL"}]
SAMPLES = [[*NOISE, _export(622)], [_export(623)], [_export(624, event="BufFileWrite")]]
# 模型按 explain 输出写的机制(计划不进台账时会被「无索引」退回)
FIRST_MECHANISM = ("stats-app 的统计查询对 trade.t_remit 近半年数据(6 个分区)做分区顺序扫描，估算约 2.39 亿行，"
                   "再按 to_acct,trans_time 做无索引支撑的大排序，排序溢出写临时文件、扫描读数据文件，持续占用磁盘读写")


class Runner:
    def __init__(self, samples, rows=None):
        self.samples, self.rows, self.calls = list(samples), dict(rows or {}), []

    def run(self, name, values=None):
        self.calls.append((name, values))
        if name == "emergency.snapshot_capture":
            n = sum(c == name for c, _ in self.calls) - 1
            return self.samples[min(n, len(self.samples) - 1)]
        return self.rows.get(name, [])


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(running_sql, "SAMPLE_INTERVAL_S", 0.0)


def _triage(tmp_path, *, kernel=KERNEL, samples=SAMPLES):
    rows = {"explain.kernel_funcs": kernel, "explain.runtime_plan": [{"gs_get_explain": line} for line in PLAN],
            runtime_plan.INDEX_SCRIPT: INDEXES}
    runner = Runner(samples, rows)
    result = pack.collect_triage(runner, query_text=IO_QUERY, kb_dir=tmp_path / "missing", detail_dir=tmp_path)
    return runner, result


def test_triage_records_the_runtime_plan_and_the_index_catalog(tmp_path):
    runner, result = _triage(tmp_path)
    item = next(ev for ev in result.evidence if ev.source == running_sql.SOURCE)
    plan = next(ev for ev in result.evidence if ev.source == runtime_plan.PLAN_SOURCE)
    assert plan.objects == item.objects and plan.objects[:2] == (PID, SID)
    assert "Sort  (rows=239438945 width=358)" in plan.summary and "cost=" not in plan.summary
    assert "Sort Key: to_acct, trans_time" in plan.summary and "Partitioned Seq Scan on t_remit" in plan.summary
    assert "已核对索引目录：CREATE UNIQUE INDEX pk_t_remit" in plan.summary and "idx_transfer_time" in plan.summary
    assert ("explain.runtime_plan", {"pid": int(PID)}) in runner.calls
    assert (runtime_plan.INDEX_SCRIPT, {"names": "'t_remit'"}) in runner.calls
    (cause,) = result.candidate_causes
    assert cause["candidate_id"] == item.id and plan.id in cause["evidence_ids"]


def test_actions_put_a_manual_cancel_first(tmp_path):
    _, result = _triage(tmp_path)
    item = next(ev for ev in result.evidence if ev.source == running_sql.SOURCE)
    choices = action_candidates(result)
    assert [c["candidate_id"] for c in choices] == ["A-%s-%s" % (item.id, code) for code in ("APP", "CHECK", "SQL")]
    cancel, check, rewrite = (ActionItem.from_dict(c["action"]) for c in choices)
    assert (cancel.priority, cancel.role, cancel.kind, cancel.executor, cancel.approval, cancel.target, cancel.manual) == (
        "P0", "止血", "应用侧处理", "应用侧", "需要且待审批", "pid=" + PID, True)
    assert cancel.text == "请stats-app 的负责人确认这次执行可以中断后，由应用侧取消会话 pid=%s 正在执行的语句 %s。" % (PID, SID)
    assert "只读，取消不改数据" in cancel.risk_reason
    assert (check.priority, rewrite.priority, rewrite.kind, rewrite.role) == ("P2", "P1", "改语句", "根治")
    for action in (cancel, check, rewrite):
        assert list(action_policy.field_errors(action)) == [], action.text


def test_template_picks_the_cancel_and_passes_the_gate(tmp_path):
    _, result = _triage(tmp_path)
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    assert len(out.encode("utf-8")) <= summary.MAX_SUMMARY_BYTES
    sample = __import__("json").loads(out.rstrip("\n").split("\n")[-2])
    item = next(ev for ev in result.evidence if ev.source == running_sql.SOURCE)
    assert sample["actions"] == [{"root_cause_id": "RC1", "candidate_id": "A-%s-APP" % item.id}]
    ledger = from_triage_pack(result, query_text=IO_QUERY)
    checked = prepare_submission(ledger, sample)
    assert checked.result.ok, checked.result.violations
    brief = render_writing_brief(ledger, checked)
    assert "P0 止血" in brief and "实施方式=由应用方经审批后人工执行" in brief and "审批=执行前要经审批" in brief


def test_the_sort_spill_mechanism_is_now_backed_by_the_plan(tmp_path):
    _, result = _triage(tmp_path)
    item = next(ev for ev in result.evidence if ev.source == running_sql.SOURCE)
    ledger = from_triage_pack(result, query_text=IO_QUERY)
    judgment = {"status": "confirmed", "root_causes": [{"candidate_id": item.id, "db_mechanism": FIRST_MECHANISM}],
                "actions": [{"root_cause_id": "RC1", "candidate_id": "A-%s-APP" % item.id}]}
    checked = prepare_submission(ledger, judgment)
    assert not [v for v in checked.result.violations if v.rule == "gate2.causal_support"], checked.result.violations


def test_without_gs_get_explain_there_is_no_plan_and_no_rewrite(tmp_path):
    runner, result = _triage(tmp_path, kernel=[{"item": "version", "detail": "openGauss 5.0.3"}])
    assert not any(ev.source == runtime_plan.PLAN_SOURCE for ev in result.evidence)
    assert not any(name == "explain.runtime_plan" for name, _ in runner.calls)
    assert [c["candidate_id"][-3:] for c in action_candidates(result)] == ["APP", "ECK"]


def test_a_writing_statement_warns_that_cancel_undoes_its_changes(tmp_path):
    write = _row(PID, secs=700, sql_id=SID, query="UPDATE trade.t_remit SET remark = '' WHERE trans_time < now()")
    _, result = _triage(tmp_path, samples=[[*NOISE, write], [write], [write]])
    item = next(ev for ev in result.evidence if ev.source == running_sql.SOURCE)
    assert running_sql.cancel_risk(item) == "取消后该语句已做的修改随之撤销，需要时在低峰重跑。"


def test_no_time_left_skips_the_runtime_plan():
    skipped = []
    fields = {"objects": (PID, SID, "trade.t_remit")}
    assert runtime_plan.runtime_plans(Runner([]), [fields], deadline=1.0, skipped=skipped, clock=lambda: 0.5) == ()
    assert "没取运行态计划" in skipped[0]


def _plan_branch_pid(tmp_path, monkeypatch, capsys, kernel=KERNEL):
    """首诊时内核没给计划;模型之后用 plan-branch --pid 看这条语句此刻的计划。"""
    from dataclasses import replace

    from common.evidence import load_ledger, save_ledger
    from test_wp5_memory_diagnose_cli_units import _load_diagnose_module  # noqa: E402

    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    _, result = _triage(tmp_path, kernel=[{"item": "version", "detail": "openGauss 5.0.3"}])
    ledger = replace(from_triage_pack(result, query_text=IO_QUERY), instance_key="10.0.0.9__coredb")
    path = str(save_ledger(ledger))
    query = "SELECT * FROM trade.t_remit WHERE trans_time >= '2026-06-01' ORDER BY to_acct, trans_time"
    runner = Runner([], {"explain.kernel_funcs": kernel, "explain.runtime_plan": [{"gs_get_explain": l} for l in PLAN],
                         "explain.session_by_pid": [{"pid": PID, "query": query}], runtime_plan.INDEX_SCRIPT: INDEXES})
    cli = _load_diagnose_module()
    monkeypatch.setattr(cli.cli, "apply_session_arg", lambda args: None)
    monkeypatch.setattr(cli, "_resolve_runner_and_key", lambda conn, timeout=None: (runner, ledger.instance_key, None))
    monkeypatch.setattr(cli.subprocess, "run", lambda command: pytest.fail("--pid 不走 sqltune 子进程"))
    assert cli.main(["plan-branch", "--session", "h9", "--ledger", path, "--pid", PID]) == 0
    return result, load_ledger(path), capsys.readouterr().out


def test_plan_branch_pid_records_the_runtime_plan_as_evidence(tmp_path, monkeypatch, capsys):
    result, ledger, out = _plan_branch_pid(tmp_path, monkeypatch, capsys)
    plan = ledger.items[-1]
    assert (plan.source, plan.kind, plan.confirmed) == (runtime_plan.PLAN_SOURCE, "measured", True) and plan.ts
    assert plan.objects[:2] == (PID, "trade.t_remit") and "已核对索引目录：CREATE UNIQUE INDEX" in plan.summary
    lines = out.splitlines()
    assert lines[0].startswith("已记入台账 %s：会话 pid=%s 此刻的运行态计划" % (plan.id, PID))
    item = next(ev for ev in result.evidence if ev.source == running_sql.SOURCE)
    choices = __import__("json").loads(next(l for l in lines if l.startswith('{"action_candidates"')))
    assert [c["candidate_id"][-3:] for c in choices["action_candidates"]] == ["APP", "ECK", "SQL"]
    assert any(l.startswith("python3 ") and " render " in l for l in lines)
    judgment = {"status": "confirmed", "root_causes": [{"candidate_id": item.id, "db_mechanism": FIRST_MECHANISM}],
                "actions": [{"root_cause_id": "RC1", "candidate_id": "A-%s-APP" % item.id}]}
    checked = prepare_submission(ledger, judgment)
    assert not [v for v in checked.result.violations if v.rule == "gate2.causal_support"], checked.result.violations


def test_plan_branch_pid_without_gs_get_explain_says_so_and_still_gives_the_block(tmp_path, monkeypatch, capsys):
    _, ledger, out = _plan_branch_pid(tmp_path, monkeypatch, capsys, kernel=[{"item": "version", "detail": "openGauss"}])
    assert not any(ev.source == runtime_plan.PLAN_SOURCE for ev in ledger.items)
    assert out.splitlines()[0].startswith("没取到会话 pid=%s 此刻的运行态计划：" % PID)
    assert '{"action_candidates"' in out and summary.SUBMIT_TITLE in out
