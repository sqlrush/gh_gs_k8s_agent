"""v1.6.1 两个微调:潜在根因(最多 3 个、各有实测依据、可挂 P0/P1)与按问题类别的响应时限。"""
import time

import pytest

from common.evidence import (EvidenceItem, EvidenceLedger, MAX_POTENTIAL_CAUSES, is_past_render_deadline,
                             potential_fallback, prepare_submission, render_deadline_s, render_writing_brief)
from common.evidence.public_answer import render_public_answer
from common.triage.budget import (BUDGETS, STOP_TIME_BUDGET, TIER_STANDARD, evaluate_stop_rules, render_deadline_for,
                                  response_limit_for)
from common.triage.candidates import question_class


def _ledger(query="交易昨天 9 点后变慢，帮我看看原因", started_at=0.0):
    return EvidenceLedger("sample", "demo", "openGauss 7.0.0 主库", eval_window={"begin": "09:10", "end": "09:20"},
                          started_at=started_at, query_text=query, items=(
        EvidenceItem("E1", "triage.lock_chain", "09:12 根会话 pid=139871 持锁阻塞 app.orders 更新，等待方语句已运行 21.3s",
                     objects=("139871", "app.orders"), category="lockwait", metric="root_waiters", value=2, ts="09:12"),
        EvidenceItem("E3", "confirm.xact_rollback_risk", "根会话采样 pid=139871，持有 2 个锁",
                     objects=("pid=139871",), category="risk"),
        EvidenceItem("E5", "采集", "app.archive 的等待方语句已运行 800 秒",
                     objects=("app.archive",), ts="09:14", metric="query_age_seconds", value=800),
        EvidenceItem("E9", "推断", "app.report 可能缺索引", objects=("app.report",), kind="inferred"),
    ))


def _root(obj, eid, title, missing="还差故障时段该对象的执行计划"):
    return {"primary_object": obj, "title": title, "evidence_ids": [eid], "missing": missing}


def _potential(*roots, actions=()):
    return {"status": "potential", "root_causes": list(roots), "actions": list(actions)}


def test_potential_roots_pass_with_measured_evidence_and_keep_missing():
    ledger = _ledger()
    sub = prepare_submission(ledger, _potential(
        _root("app.orders", "E1", "app.orders 上 pid=139871 持锁阻塞更新"),
        _root("app.archive", "E5", "app.archive 上的长语句拖慢写入", missing="还差这条语句在 9 点后的等待事件")))
    assert sub.result.ok, sub.result.violations
    assert sub.judgment.status == "potential"
    roots = sub.judgment.confirmed_root_causes()
    assert [r.primary_object for r in roots] == ["app.orders", "app.archive"]
    assert roots[1].missing == "还差这条语句在 9 点后的等待事件"
    brief = render_writing_brief(ledger, sub)
    assert "潜在根因（共 2 个，尚未确证）" in brief
    assert "1. app.orders 上 pid=139871 持锁阻塞更新" in brief
    assert "还差什么才能确证（提交者）：还差这条语句在 9 点后的等待事件" in brief
    assert "要说成已确认还差的实测" in brief and "因果闭环" not in brief
    assert "**潜在根因**" in brief
    assert "不写未确证猜测" not in brief       # 已确证出口的禁令不能出现在潜在根因素材里
    answer = render_public_answer(sub)
    assert "2 个潜在根因" in answer and "还差这条语句在 9 点后的等待事件" in answer
    lines = answer.splitlines()
    assert "**潜在根因**" in lines and "**下一步**" in lines        # 小标题独占一行,块后接小标题收住
    assert lines.index("**潜在根因**") < lines.index("**下一步**")
    assert sum(1 for line in lines if line[:3] in ("1. ", "2. ", "3. ")) == 2


def test_potential_writing_brief_follows_eval_block_rules():
    """写作要求与 Harbor 的潜在根因块口径一致:小标题独占一行、顶层条目最多 3 条、块后接小标题、不用候选列表措辞。"""
    ledger = _ledger()
    sub = prepare_submission(ledger, _potential(_root("app.orders", "E1", "app.orders 上 pid=139871 持锁阻塞更新")))
    brief = render_writing_brief(ledger, sub)
    for phrase in ("`**潜在根因**` 独占一行", "顶层编号条目", "不拆成「实测依据：」「还差：」", "独占一行的小标题",
                   "「可能是 / 疑似」只许出现在潜在根因块里", "「候选原因」", "「以下几种可能」"):
        assert phrase in brief, phrase


def test_potential_root_wording_may_hedge_but_confirmed_may_not():
    ledger = _ledger()
    hedged = _root("app.orders", "E1", "可能是 app.orders 上 pid=139871 持锁阻塞更新")
    assert prepare_submission(ledger, _potential(hedged)).result.ok
    confirmed = {"status": "confirmed", "root_causes": [{**hedged, "app_view": "写入排队", "db_mechanism": "持锁阻塞",
                                                         "confirm_check": {k: ["E1"] for k in (
                                                             "exists_ids", "time_match_ids", "magnitude_ids",
                                                             "chain_closed_ids")}}]}
    assert not prepare_submission(ledger, confirmed).result.ok


def test_potential_roots_are_capped_at_three():
    ledger = _ledger()
    roots = [_root("app.orders", "E1", "app.orders 持锁阻塞更新"), _root("app.archive", "E5", "app.archive 长语句"),
             _root("pid=139871", "E3", "pid=139871 持锁未提交"), _root("app.orders", "E1", "app.orders 更新排队")]
    sub = prepare_submission(_ledger(), _potential(*roots, actions=[
        {"root_cause_id": "RC4", "priority": "P1", "text": "请应用负责人排查 app.orders 的更新批次", "evidence_ids": ["E1"]}]))
    assert sub.result.ok, sub.result.violations
    assert len(sub.judgment.confirmed_root_causes()) == MAX_POTENTIAL_CAUSES == 3
    assert not sub.judgment.actions
    assert any(c.field == "root_causes" and "最多 3 个" in c.reason for c in sub.corrections)


@pytest.mark.parametrize("eid", ["E9", "E77"])
def test_potential_root_needs_real_measured_evidence(eid):
    sub = prepare_submission(_ledger(), _potential(_root("app.report", eid, "app.report 缺索引走全表扫描")))
    assert not sub.result.ok
    assert any(v.rule in ("gate1.potential_evidence", "gate5.fake_evidence") for v in sub.result.violations)


def test_potential_root_object_must_appear_in_its_evidence():
    sub = prepare_submission(_ledger(), _potential(_root("app.report", "E1", "app.report 统计信息过期")))
    assert not sub.result.ok


def test_potential_root_can_carry_p1_action():
    ledger = _ledger()
    action = {"root_cause_id": "RC1", "priority": "P1", "kind": "应用侧处理", "executor": "应用侧", "approval": "不需要",
              "text": "请应用负责人回收连接", "evidence_ids": ["E1", "E3"],
              "why": "根会话持锁阻塞 app.orders 更新", "verify": "回收后复查阻塞链", "risk_reason": "未提交的改动会回滚"}
    sub = prepare_submission(ledger, _potential(_root("app.orders", "E1", "app.orders 上 pid=139871 持锁阻塞更新"),
                                                actions=[action]))
    assert sub.result.ok, sub.result.violations
    assert [a.priority for a in sub.judgment.actions] == ["P1"]
    assert "**处置建议（P1）**" in render_writing_brief(ledger, sub)


def test_inconclusive_still_forbids_p0_p1():
    raw = {"status": "inconclusive", "inconclusive": {"confirmed_so_far": "已取得 3 条实测", "missing_evidence": "缺故障时段记录",
                                                       "next_step": "补充故障时段的运行记录"},
           "actions": [{"priority": "P1", "text": "请应用负责人回收连接", "evidence_ids": ["E1"]}]}
    sub = prepare_submission(_ledger(), raw)
    assert not sub.judgment.actions or not sub.result.ok


def test_confirmed_without_four_conditions_falls_back_to_potential():
    ledger = _ledger()
    raw = {"status": "confirmed", "root_causes": [
        {"primary_object": "app.orders", "title": "app.orders 上 pid=139871 持锁阻塞更新", "app_view": "写入排队",
         "db_mechanism": "根会话持锁阻塞更新", "evidence_ids": ["E1"], "confirm_check": {"exists_ids": ["E1"]}}]}
    failed = prepare_submission(ledger, raw)
    assert not failed.result.ok
    accepted = potential_fallback(ledger, failed)
    assert accepted is not None and accepted.result.ok, accepted and accepted.result.violations
    assert accepted.judgment.status == "potential"
    assert any(c.field == "status" and c.original == "confirmed" for c in accepted.corrections)
    brief = render_writing_brief(ledger, accepted)
    assert "缺现象发生时间与故障时段对得上的读数" in brief and "缺把它和用户看到的现象直接连起来的读数" in brief


def test_fallback_refuses_without_measured_support():
    ledger = _ledger()
    raw = {"status": "confirmed", "root_causes": [
        {"primary_object": "app.report", "title": "app.report 缺索引", "app_view": "报表慢", "db_mechanism": "全表扫描",
         "evidence_ids": ["E9"]}]}
    failed = prepare_submission(ledger, raw)
    assert not failed.result.ok
    assert potential_fallback(ledger, failed) is None
    assert potential_fallback(ledger, prepare_submission(ledger, {"status": "inconclusive"})) is None


@pytest.mark.parametrize("query, cls, deadline, limit", [
    ("交易昨天 9 点后变慢，帮我看看原因", "analysis", 150.0, 180.0),
    ("这条慢 SQL 怎么优化", "analysis", 150.0, 180.0),
    ("数据库版本是多少", "search", 45.0, 60.0),
    ("当前是主库还是备库", "search", 45.0, 60.0),
])
def test_question_class_sets_deadline(query, cls, deadline, limit):
    assert question_class(query) == cls
    assert render_deadline_for(cls) == deadline and response_limit_for(cls) == limit
    t0 = time.time() - 1000
    ledger = _ledger(query=query, started_at=t0)
    assert render_deadline_s(ledger) == deadline
    assert not is_past_render_deadline(ledger, now=t0 + deadline - 0.1)
    assert is_past_render_deadline(ledger, now=t0 + deadline)
    assert is_past_render_deadline(ledger, now=t0 + 10, deadline_s=10)   # 调用方仍可再收紧


def test_standard_tier_budget_for_analysis_questions():
    spec = BUDGETS[TIER_STANDARD]
    assert (spec.max_model_steps, spec.hard_limit_s, spec.render_deadline_s) == (4, 180.0, 150.0)
    assert evaluate_stop_rules(tier=TIER_STANDARD, elapsed_s=45.5, steps_used=1).code != STOP_TIME_BUDGET
    assert evaluate_stop_rules(tier=TIER_STANDARD, elapsed_s=150.0, steps_used=1).code == STOP_TIME_BUDGET


def test_potential_title_with_unmeasured_number_falls_back_to_measured_summary():
    ledger = _ledger()
    sub = prepare_submission(ledger, _potential(_root("app.archive", "E5", "app.archive 上的长语句拖慢写入")))
    assert sub.judgment.confirmed_root_causes()[0].title == "app.archive 上的长语句拖慢写入"
    sub = prepare_submission(ledger, _potential(_root("app.archive", "E5", "app.archive 上的长语句跑了 3600 秒")))
    assert sub.result.ok, sub.result.violations
    assert not sub.judgment.confirmed_root_causes()[0].title
    brief = render_writing_brief(ledger, sub)
    assert "1. app.archive 的等待方语句已运行 800 秒" in brief and "3600" not in brief.split("### 正文禁提")[0]


def test_cli_closes_out_as_potential_after_last_retry(tmp_path, monkeypatch, capsys):
    """最后一次修正机会用完时:已确证根因凑不齐四条件但有实测支撑,按潜在根因收口而不是「还不能确定根因」。"""
    import importlib.util
    import io
    import json
    import pathlib
    from dataclasses import replace

    from common.evidence import load_latest, save_ledger

    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    script = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"
    spec = importlib.util.spec_from_file_location("diagnose_potential", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    ledger = replace(_ledger(started_at=time.time()), retry_count=2)
    path = save_ledger(ledger)
    raw = {"status": "confirmed", "root_causes": [
        {"primary_object": "app.orders", "title": "app.orders 上 pid=139871 持锁阻塞更新", "app_view": "写入排队",
         "db_mechanism": "根会话持锁阻塞更新", "evidence_ids": ["E1"], "confirm_check": {"exists_ids": ["E1"]}}]}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(raw)))
    assert mod.main(["render", "--ledger", str(path), "--judgment", "-"]) == 0
    out = capsys.readouterr()
    assert "潜在根因（共 1 个，尚未确证）" in out.out and "已按可能性整理成潜在根因" in out.err
    saved = load_latest(ledger.instance_key)
    assert saved.status == "potential" and not saved.degraded
