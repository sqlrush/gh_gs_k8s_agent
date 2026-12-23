"""巡检档证据门与写作微调:混淆对表态、单一来源、处置写法、禁用措辞 / 零反问、证据时间窗、同行复核追加、
写作指令;诊断台账(不带巡检标记)一律不经过这些检查。"""
import pytest

from common.evidence import gate, inspect_gate as ig, inspect_writing as iw, peer_review, renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.triage import budget

WINDOW = {"begin": "2026-12-11 09:30:00", "end": "2026-12-11 10:00:00"}
MARK = {"session_id": "ses_x", "window": WINDOW, "deadline_s": 300}


def _items():
    return (EvidenceItem(id="E1", source="triage.lock_chain", summary="阻塞链：pid 4242 持锁 380 秒",
                         ts="2026-12-11 09:50:00"),
            EvidenceItem(id="E2", source="api:api.tpops.alarm.records", summary="告警 1 条：锁等待超阈值",
                         category="inspect", metric="phenomenon", ts="2026-12-11 09:45:00"),
            EvidenceItem(id="E3", source="api:api.tpops.alarm.records", summary="上周的告警",
                         category="inspect", metric="phenomenon", ts="2026-12-01 09:45:00"))


def _ledger(mark=MARK):
    return EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="e", items=_items(), inspect=dict(mark))


def _confirmed(evidence=("E1", "E2"), **kw):
    data = {"status": "confirmed",
            "root_causes": [{"id": "RC1", "title": "长事务持锁阻塞转账语句", "app_view": "a",
                             "db_mechanism": "行锁等待", "evidence_ids": list(evidence)}],
            "actions": [{"priority": "P1", "owner": "dba", "root_cause_id": "RC1", "evidence_ids": ["E1"],
                         "target": "会话 4242", "text": "结束持锁会话 pid=4242"}]}
    data.update(kw)
    return StructuredJudgment.from_dict(data)


def _rules(ledger, judgment):
    return [rule for _f, rule, _m in ig.errors(ledger, judgment)]


def test_confusion_pair_needs_both_sides():
    assert _rules(_ledger(), _confirmed()) == ["inspect.confusion_pair"]
    stated = _confirmed(data_interpretation="是锁等待不是 CPU：E1 显示阻塞链，CPU 没有升高")
    assert _rules(_ledger(), stated) == []
    excluded = _confirmed(investigation_trace={"excluded": [{"hypothesis": "CPU 打满", "reason": "锁等待占主导"}]})
    assert _rules(_ledger(), excluded) == []


def test_single_source_only_for_confirmed():
    said = {"data_interpretation": "是锁不是 CPU"}
    assert "inspect.single_source" in _rules(_ledger(), _confirmed(evidence=("E1",), **said))
    potential = StructuredJudgment.from_dict({**_confirmed(evidence=("E1",), **said).to_dict(), "status": "potential"})
    assert "inspect.single_source" not in _rules(_ledger(), potential)


@pytest.mark.parametrize("action,ok", [
    ({"target": "会话 4242", "text": "结束持锁会话 pid=4242"}, True),
    ({"target": "表 app.orders", "text": "收集 app.orders 的统计信息"}, True),
    ({"target": "", "text": "结束持锁会话 pid=4242"}, False),
    ({"target": "会话", "text": "结束持锁的会话"}, False),
    ({"target": "会话", "text": "结束持锁的会话", "candidate_id": "C1"}, True),     # 候选给出的处置由门 3 管
])
def test_action_form(action, ok):
    j = _confirmed(data_interpretation="是锁不是 CPU",
                   actions=[{"priority": "P1", "owner": "dba", "root_cause_id": "RC1", "evidence_ids": ["E1"],
                             **action}])
    assert ("inspect.action_form" not in _rules(_ledger(), j)) is ok


@pytest.mark.parametrize("text", ["建议持续关注锁等待", "请提供业务日志后再定", "需要我继续排查吗"])
def test_banned_and_asking_wording(text):
    j = _confirmed(data_interpretation="是锁不是 CPU。" + text)
    errs = ig.errors(_ledger(), j)
    assert [r for _f, r, _m in errs] == ["inspect.banned_wording"] and errs[0][0] == "data_interpretation"


def test_cited_api_evidence_must_be_in_window():
    j = _confirmed(evidence=("E1", "E3"), data_interpretation="是锁不是 CPU")
    errs = [e for e in ig.errors(_ledger(), j) if e[1] == "inspect.off_window"]
    assert len(errs) == 1 and "E3（2026-12-01 09:45:00）" in errs[0][2]


def test_health_issue_p0_needs_concrete_action():
    j = StructuredJudgment.from_dict({"status": "issues_found", "health_issues": [
        {"severity": "P0", "title": "连接数逼近上限", "impact": "i", "action": "调大连接数", "evidence_ids": ["E1"]}]})
    assert "inspect.action_form" in _rules(_ledger(), j)


def test_diagnosis_ledger_skips_inspect_checks(monkeypatch):
    plain = EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="e", items=_items())
    assert ig.errors(plain, _confirmed()) == []
    assert ig.checklist_extra(plain) == ("", ())

    def boom(*_a, **_k):
        raise AssertionError("诊断台账不应走巡检检查")
    monkeypatch.setattr(ig, "errors", boom)
    result = gate.validate(plain, _confirmed())
    assert not any(v.rule.startswith("inspect.") for v in result.violations)


def test_gate_validate_adds_inspect_rules():
    result = gate.validate(_ledger(), _confirmed(data_interpretation="建议持续关注"))
    rules = {v.rule for v in result.violations}
    assert {"inspect.confusion_pair", "inspect.banned_wording"} <= rules and not result.ok


def test_peer_review_appends_inspect_questions():
    inspect_list = peer_review.build_critic_checklist(_ledger(), _confirmed(), force=True)
    assert inspect_list.reason == ig.INSPECT_REASON
    assert inspect_list.questions[-3:] == ig.INSPECT_QUESTIONS
    plain = EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="e", items=_items())
    diag = peer_review.build_critic_checklist(plain, _confirmed(), force=True)
    assert diag.reason == "用户/深挖流程显式要求同行复核" and len(diag.questions) == 4


def test_writing_instructions_follow_marks(tmp_path):
    mark = {**MARK, "sparse": True, "alert_verdict": "recovered", "alert_basis": "此刻 CPU 30%",
            "onset": "约从 2026-12-11 09:31:00 开始，突增", "unchecked": ["api.a"], "work": str(tmp_path)}
    lines = iw.instructions(_ledger(mark), _confirmed(data_interpretation="是锁不是 CPU"))
    text = "\n".join(lines)
    assert lines[0] == iw.NO_READER_LINE
    for needle in ("本次依据", "曾经发生、此刻已恢复", "此刻 CPU 30%", "约从 2026-12-11 09:31:00 开始",
                   "照抄原值", "api.a", "混淆对"):
        assert needle in text
    (tmp_path / "state.json").write_text('{"unchecked": ["api.b", "onset"]}', encoding="utf-8")
    assert "api.b、onset" in "\n".join(iw.instructions(_ledger(mark), _confirmed()))


def test_fact_lines_only_cited_api_evidence():
    lines = iw.fact_lines(_ledger(), _confirmed())
    assert len(lines) == 3 and "[E2]" in lines[2] and "api.tpops.alarm.records" in lines[2]
    assert iw.fact_lines(_ledger(), _confirmed(evidence=("E1",))) == []


def test_render_deadline_only_changes_for_inspect():
    plain = EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="e", query_text="为什么慢")
    assert renderer.render_deadline_s(plain) == renderer.render_deadline_for(
        renderer.question_class("为什么慢"), compound=False)
    assert renderer.render_deadline_s(_ledger()) == 255.0
    assert renderer.render_deadline_s(_ledger({**MARK, "deadline_s": 900})) == budget.inspect_render_deadline_s(600)


def test_unresolved_proposal_blocks_a_healthy_inspection_not_a_diagnostic_conclusion():
    from dataclasses import replace

    healthy = StructuredJudgment.from_dict({"status": "healthy"})
    pending = ({"status": "duplicate", "proposal_id": "P-20261223-abbe12"},)
    assert "inspect.pending_request" in _rules(replace(_ledger(), wl_proposals=pending), healthy)
    assert "inspect.pending_request" not in _rules(replace(_ledger({}), wl_proposals=pending), healthy)
    assert "inspect.pending_request" not in _rules(_ledger(), healthy)
    assert "inspect.pending_request" not in _rules(replace(_ledger(), wl_proposals=pending), _confirmed())
