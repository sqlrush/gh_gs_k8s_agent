"""分析类复合题自动延长(v1.6.1):首轮发现不止一条独立线索时 180 → 300 秒、150 → 260 秒截止,不再问用户。

判据复用首诊的候选根因(candidate_causes,首诊与证据门共用)与调度分支(锁阻塞 / SQL / 内存),
同一方向不重复计数,变更追溯、知识库复核、WDR 负载画像等互证分支不单独算方向;
只对标准档分析类、首诊尚未收敛的情况生效,深挖档与搜索类不变。
"""
import importlib.util
import io
import json
import pathlib
import time
from types import SimpleNamespace

import pytest

from common.evidence import (EvidenceLedger, from_triage_pack, is_past_render_deadline, load_ledger, render_deadline_s,
                             save_ledger)
from common.triage import budget, compound, dispatch, pack, summary
from common.triage.history import SOURCE as HISTORICAL_LOCK

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"
QUERY = "下单更新卡住，报表查询变慢：select id from app.invoice where due = 3"
LOCK_AND_QUERY = {
    "topsql.top_sql": [dict(unique_sql_id="42", calls=1, avg_ms=20, total_sec=.02, query="select * from app.invoice")],
    "change.recent_ddl": [dict(schema_name="app", object_name="unrelated", object_type="r")],
    "lockwait.chain": [dict(sessionid="8", block_sessionid="7")],
    "lockwait.pairs": [dict(holder_pid="7", holder_sessionid="7", holder_state="idle in transaction",
                           holder_query="update app.invoice set due=3", waiter_pid="8", holder_app="accounting")],
    "emergency.snapshot_capture": [dict(sessionid="8", state="active", block_sessionid="7", client_connection=1)],
}
CONTINUE = budget.evaluate_stop_rules()


class Runner:
    def __init__(self, rows):
        self.rows = rows

    def run(self, name, _values=None):
        return self.rows.get(name, [])


def _plan(*ids, started_at=1000.0):
    branches = tuple(dispatch.DispatchBranch(id=i, hypothesis="h", skill="gaussdb-lockwait", command="lockwait.py",
                                             args=(), question="q", est_seconds=22.0) for i in ids)
    return dispatch.DispatchPlan(mode="fanout", reason="", started_at=started_at, render_deadline_s=150.0,
                                 hard_limit_s=180.0, branch_timeout_s=60.0, max_parallel=3, serial_est_s=44.0,
                                 parallel_est_s=34.0, branches=branches)


def _assess(cands=(), plan_ids=(), *, query=QUERY, stop=CONTINUE):
    evidence = [SimpleNamespace(id=cid, source=src) for cid, src, _obj in cands]
    groups = [{"candidate_id": cid, "title": "候选", "primary_object": obj} for cid, _src, obj in cands]
    return compound.assess_compound(query_text=query, candidates=groups, evidence=evidence,
                                    plan=_plan(*plan_ids), stop=stop)


def _diagnose(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    spec = importlib.util.spec_from_file_location("diagnose_compound", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_compound_tier_is_300_260_for_analysis_only_and_other_tiers_unchanged():
    assert (budget.response_limit_for("analysis", compound=True), budget.render_deadline_for("analysis", compound=True)) \
        == (budget.COMPOUND_LIMIT_S, budget.COMPOUND_RENDER_DEADLINE_S) == (300.0, 260.0)
    assert budget.render_deadline_for("", compound=True) == 260.0           # 不认识的类别按分析类
    assert (budget.response_limit_for("search", compound=True), budget.render_deadline_for("search", compound=True)) == (60.0, 45.0)
    assert (budget.response_limit_for("analysis"), budget.render_deadline_for("analysis")) == (180.0, 150.0)
    deep, standard = budget.BUDGETS[budget.TIER_DEEP], budget.BUDGETS[budget.TIER_STANDARD]
    assert (deep.max_model_steps, deep.hard_limit_s, deep.render_deadline_s) == (6, 300.0, 260.0)
    assert (standard.max_model_steps, standard.hard_limit_s, standard.render_deadline_s) == (4, 180.0, 150.0)


@pytest.mark.parametrize("cands,plan_ids,leads,extended", [
    # 锁链候选 + 独立查询的计划分支:两个方向
    ([("E2", "triage.lock_chain", "pid=7")], ("B_SQL",), ("锁阻塞 pid=7", "SQL"), True),
    # 锁链候选 + 复核同一锁链的分支:只算一个方向
    ([("E2", "triage.lock_chain", "pid=7")], ("B_LOCK",), ("锁阻塞 pid=7",), False),
    # 变更追溯、知识库复核是为已有异常做互证,不单独算方向
    ([], ("B_LOCK", "B_CHANGE", "B_KB"), ("锁阻塞",), False),
    # 两个根会话各自阻塞:多根因
    ([("E2", "triage.lock_chain", "pid=7"), ("E3", "triage.lock_chain", "pid=9")], (),
     ("锁阻塞 pid=7", "锁阻塞 pid=9"), True),
    ([], ("B_MEM", "B_SQL"), ("内存", "SQL"), True),
    # WDR 负载画像与窗口元凶 SQL 是同一方向的两步
    ([], ("B_WDR_LOAD", "B_WDR_SQL", "B_KB_NORM"), ("SQL",), False),
    ([("E4", "triage.sql_delta", "SQL 555")], ("B_SQL",), ("SQL 555",), False),        # 对象已带方向前缀,不重复
    ([("E5", HISTORICAL_LOCK, "会话 42")], ("B_SQL",), ("锁阻塞 会话 42", "SQL"), True),
])
def test_leads_reuse_candidates_and_anomaly_branches_without_double_counting(cands, plan_ids, leads, extended):
    result = _assess(cands, plan_ids)
    assert result.leads == leads and result.extended is extended
    assert (result.limit_s, result.render_deadline_s) == ((300.0, 260.0) if extended else (180.0, 150.0))


@pytest.mark.parametrize("query,stop", [
    (QUERY, budget.evaluate_stop_rules(top_cause_confirmed=True, top_cause_share_pct=90.0)),   # 首诊已收敛
    (QUERY, budget.evaluate_stop_rules(tier="fast")),                                          # 快答档
    (QUERY, budget.evaluate_stop_rules(tier="deep")),                                          # 深挖档仍按原流程
    ("数据库版本是多少", CONTINUE),                                                              # 搜索类
])
def test_no_extension_when_converged_or_not_standard_analysis(query, stop):
    two_roots = [("E2", "triage.lock_chain", "pid=7"), ("E3", "triage.lock_chain", "pid=9")]
    result = _assess(two_roots, ("B_SQL",), query=query, stop=stop)
    assert len(result.leads) == 3 and not result.extended and result.notice() == ""


def test_notice_separates_directions_whose_titles_have_their_own_commas():
    """来源未登记的候选按标题算方向,标题里的「、」不能读成多出来的方向:方向之间用「；」。"""
    groups = [{"candidate_id": "E2", "title": "甲、乙两类会话堆积", "primary_object": "应用 x"},
              {"candidate_id": "E3", "title": "SQL", "primary_object": "SQL 9"}]
    evidence = [SimpleNamespace(id="E2", source="triage.other"), SimpleNamespace(id="E3", source="triage.sql_delta")]
    result = compound.assess_compound(query_text=QUERY, candidates=groups, evidence=evidence, plan=_plan(), stop=CONTINUE)
    assert result.leads == ("甲、乙两类会话堆积 应用 x", "SQL 9")
    assert "（甲、乙两类会话堆积 应用 x；SQL 9）" in result.notice() and "SQL SQL" not in result.notice()


def test_notice_names_the_directions_and_plan_deadlines_follow_the_extension():
    result = _assess([("E2", "triage.lock_chain", "pid=7")], ("B_SQL",))
    assert result.notice() == ("时限：发现 2 个独立方向（锁阻塞 pid=7；SQL），本轮时限自动延长到 300 秒，"
                               "260 秒截止取证，不必征求用户同意。")
    assert result.to_dict() == {"leads": ["锁阻塞 pid=7", "SQL"], "extended": True,
                                "limit_s": 300.0, "render_deadline_s": 260.0}
    started = time.time() - 190
    plain = _plan("B_SQL", started_at=started)
    longer = compound.extend_plan(plain, result)
    assert (longer.render_deadline_s, longer.hard_limit_s, plain.render_deadline_s) == (260.0, 300.0, 150.0)
    deadline = lambda p: int(dispatch.branch_command(p.branches[0], p).rsplit("--branch-deadline ", 1)[1].split()[0])
    assert deadline(plain) <= started + 150 and deadline(longer) >= time.time() + 55   # 分支仍受 60 秒分支时限约束
    assert compound.extend_plan(plain, _assess()) is plain and compound.extend_plan(None, result) is None


def test_triage_with_lock_and_independent_query_extends_and_ledger_keeps_the_new_deadline(tmp_path):
    result = pack.collect_triage(Runner(LOCK_AND_QUERY), query_text=QUERY, kb_dir=tmp_path / "missing",
                                 detail_dir=tmp_path / "details")
    assert not result.stop_decision.should_stop and [b.id for b in result.dispatch_plan.branches] == ["B_SQL"]
    assert result.compound.extended and result.compound.leads == ("锁阻塞 pid=7", "SQL")
    assert (result.dispatch_plan.render_deadline_s, result.dispatch_plan.hard_limit_s) == (260.0, 300.0)
    assert result.to_dict()["compound"]["extended"] is True
    assert summary.render_triage_summary(result).splitlines()[1] == result.compound.notice()
    stdout = summary.render_triage_stdout(result, str(tmp_path / "ledger.json"))
    assert result.compound.notice() in stdout and len(stdout.encode("utf-8")) <= summary.MAX_SUMMARY_BYTES
    ledger = EvidenceLedger.from_dict(from_triage_pack(result, query_text=QUERY).to_dict())
    assert ledger.compound_leads == ("锁阻塞 pid=7", "SQL") and render_deadline_s(ledger) == 260.0
    t0 = ledger.started_at
    assert not is_past_render_deadline(ledger, now=t0 + 200) and is_past_render_deadline(ledger, now=t0 + 260)
    assert is_past_render_deadline(ledger, now=t0 + 150, deadline_s=150)          # 调用方仍可再收紧


def test_single_lock_without_another_direction_keeps_180_seconds(tmp_path):
    result = pack.collect_triage(Runner(LOCK_AND_QUERY), query_text="下单更新卡住", kb_dir=tmp_path / "missing",
                                 detail_dir=tmp_path / "details")
    assert len(result.candidate_causes) == 1 and not result.compound.extended
    assert "时限：" not in summary.render_triage_summary(result)
    ledger = from_triage_pack(result, query_text="下单更新卡住")
    assert ledger.compound_leads == () and render_deadline_s(ledger) == 150.0
    assert result.dispatch_plan.render_deadline_s == 150.0
    assert EvidenceLedger.from_dict({"ledger_id": "old", "query_text": "更新卡住"}).compound_leads == ()   # 旧台账照读


def test_diagnose_triage_receipt_and_remaining_budget_follow_the_extension(tmp_path, monkeypatch, capsys):
    cli = _diagnose(tmp_path, monkeypatch)
    monkeypatch.setenv("GSDB_RENDER_CALL", "call-compound")
    monkeypatch.setattr(cli, "_resolve_runner_and_key", lambda *_a, **_kw: (Runner(LOCK_AND_QUERY), "inst", None))
    assert cli.main(["triage", "--query", QUERY]) == 0
    out = capsys.readouterr().out
    assert "发现 2 个独立方向（锁阻塞 pid=7；SQL），本轮时限自动延长到 300 秒" in out
    clock = json.loads(next(line for line in out.splitlines() if line.startswith("GSDB_TRIAGE_CLOCK "))
                       .split(" ", 1)[1])
    ledger = load_ledger(clock["ledger_file"])
    assert clock["compound"] is True and ledger.compound_leads
    assert abs(clock["deadline_ms"] - (ledger.started_at + 260) * 1000) < 2
    # 原 150 秒截止线之后仍可合并分支、继续采集
    monkeypatch.setattr(time, "time", lambda: ledger.started_at + 200)
    monkeypatch.setattr("sys.stdin", io.StringIO("[]"))
    assert cli.main(["merge-branches", "--ledger", clock["ledger_file"]]) == 0
    merged = json.loads(capsys.readouterr().out)
    assert merged["past_deadline"] is False and merged["remain_to_deadline_s"] == 60.0
    assert cli.main(["confirm", "--pid", "7", "--ledger", clock["ledger_file"]]) == 0
    assert json.loads(capsys.readouterr().out)["past_deadline"] is False
    monkeypatch.setattr(time, "time", lambda: ledger.started_at + 260)
    monkeypatch.setattr(cli, "_resolve_runner_and_key", lambda *_a, **_kw: pytest.fail("到点还在建立连接"))
    assert cli.main(["confirm", "--pid", "7", "--ledger", clock["ledger_file"]]) == 0
    assert json.loads(capsys.readouterr().out)["past_deadline"] is True


@pytest.mark.parametrize("leads,code", [(("锁阻塞 pid=7", "SQL"), 2), ((), 0)])
def test_render_after_150_seconds_still_allows_a_correction_only_for_the_compound_ledger(
        tmp_path, monkeypatch, capsys, leads, code):
    cli = _diagnose(tmp_path, monkeypatch)
    monkeypatch.setenv("GSDB_RENDER_CALL", "call-render")
    stamp = time.time() - 200
    path = save_ledger(EvidenceLedger("compound", "test", "测试主库", started_at=stamp, query_text=QUERY,
                                      compound_leads=leads))
    monkeypatch.setattr("sys.stdin", io.StringIO('{"status":"confirmed"}'))
    assert cli.main(["render", "--ledger", str(path), "--judgment", "-"]) == code
    raw = capsys.readouterr()
    if leads:
        assert "第 1 次退回" in raw.err
        receipt = json.loads(raw.out.split("GSDB_RENDER_RETRY ", 1)[1].splitlines()[0])
        assert abs(receipt["deadline_ms"] - (stamp + 260) * 1000) < 2
    else:
        assert "还不能确定根因" in raw.out and load_ledger(str(path)).compound_leads == ()
