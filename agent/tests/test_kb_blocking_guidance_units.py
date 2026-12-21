"""已确认的阻塞链可以证伪历史先例，知识库的升级路径不能授予即时处置权限。"""
from dataclasses import replace

import pytest

from common.evidence import EvidenceItem, EvidenceLedger, StructuredJudgment, prepare_submission, render_writing_brief
from common.triage.candidates import action_candidates
from common.triage.knowledge import knowledge_guidance


CASE = {"id": "S2-20240109", "title": "空闲事务持锁阻塞更新", "conclusion": "已确认", "score": 0.85,
        "versions": ["5.0.*", "7.0.*"], "anti_patterns": ["禁止首选直接断开数据库会话"],
        "action_conditions": ["先经应用侧释放连接池或回滚异常事务，仅应用无响应时由 DBA 人工断开"],
        "sections": {"最终验证": "连接池仍取到失效连接，触发重试。"}}
RULE = {"id": "GS-XACT-009", "severity": "强制",
        "rule": "空闲事务引发锁阻塞时优先由应用侧回收连接池，不将数据库侧强杀会话作为第一选择。"}


def sample(state="active", case=CASE, rule=RULE):
    row = EvidenceItem("E1", "triage.lock_chain",
                       f"阻塞根会话 731(batch, state={state}，事务已持续 30.0s) 挡住 1 个等待会话。",
                       metric="root_waiters", value=1, objects=("731", "batch"))
    return EvidenceLedger("L", "demo", "demo｜openGauss 5.0.3，主库", items=(row,), query_text="更新卡住",
                          kb_hits={"precedents": [case], "rules": [rule] if rule else []})


def submit(ledger, kb):
    choice = action_candidates(ledger)[0]
    return prepare_submission(ledger, {"status": "confirmed", "root_causes": [{"candidate_id": "E1"}],
                              "actions": [{"root_cause_id": "RC1", "candidate_id": choice["candidate_id"]}],
                              "kb_adoption": kb})


@pytest.mark.parametrize("matched", [False, True])
def test_measured_contradiction_has_both_sides_even_if_submission_misclassified_case(matched):
    ledger = sample()
    kb = {"precedent_matched": matched, "precedent_id": CASE["id"], "precedent_note": "同类阻塞",
          "adopted_rule_ids": [RULE["id"]]}
    result = submit(ledger, kb)
    assert result.result.ok, result.result.violations
    adopted = result.judgment.kb_adoption
    assert not adopted.precedent_matched and not adopted.adopted_rule_ids
    assert adopted.rejected_precedent_evidence_ids == ("E1",)
    assert {a.role for a in result.judgment.actions} == {"止血", "根治"}
    guidance = knowledge_guidance(result.judgment, ledger)
    assert guidance["comparisons"] == [dict(case_id=CASE["id"], evidence_id="E1", similarity="持锁事务阻塞后续请求",
                                            expected="state=idle in transaction", observed="state=active")]
    assert not guidance["fallbacks"]
    facts = render_writing_brief(ledger, result).split("### 正文禁提")[0]
    assert all(value in facts for value in ("需讲清未采用的先例对照", "state=idle in transaction", "state=active", CASE["id"]))
    assert "采用的历史案例" not in facts and "遵循规范" not in facts


def test_explicit_refutation_cannot_borrow_a_missing_or_unrelated_measurement():
    ledger = sample(rule=None)
    for ref in ("E999", "E2"):
        other = replace(ledger.items[0], id="E2", objects=("942",), summary="其他会话状态为 state=active")
        result = submit(replace(ledger, items=(*ledger.items, other)),
                        {"precedent_id": CASE["id"], "not_adopted_reason": "state=active",
                         "rejected_precedent_evidence_ids": [ref]})
        assert not result.result.ok


def test_idle_state_in_sql_text_is_not_the_state_of_the_holder():
    ledger = sample()
    item = replace(ledger.items[0], summary=ledger.items[0].summary + "持锁方语句 select 'state=idle in transaction'")
    choices = action_candidates(replace(ledger, items=(item,)))
    assert all(not row["action"]["kb_ref_id"] and not row.get("conditional_fallbacks") for row in choices)


def test_fallback_is_available_as_a_conditional_candidate_without_granting_session_end():
    ledger = sample("idle in transaction")
    choices = action_candidates(ledger)
    relief = next(row for row in choices if row["action"]["role"] == "止血")
    fallback, = relief["conditional_fallbacks"]
    assert fallback["condition"] == "应用无响应" and fallback["source_id"] == CASE["id"]
    assert fallback["target"] == "pid=731" and fallback["executor"] == "DBA"
    assert "审批" in fallback["approval"] and "连接池" in fallback["pool_action"]
    assert fallback["approval_basis"] == "本次结束会话的审批要求"
    assert fallback["pool_basis"] == "依据旧案验证结果提出的配套建议"
    assert all(row["action"]["kind"] != "结束会话" for row in choices)
    result = submit(ledger, {"precedent_matched": True, "precedent_id": CASE["id"], "adopted_rule_ids": [RULE["id"]]})
    assert result.result.ok, result.result.violations
    assert knowledge_guidance(result.judgment, ledger)["fallbacks"] == [fallback]
    facts = render_writing_brief(ledger, result).split("### 正文禁提")[0]
    assert all(term in facts for term in ("没奏效时的升级做法", "应用无响应", "针对此会话的审批", "重置连接池中的失效连接"))
    raw = result.judgment.to_dict()
    raw["actions"].append(dict(kind="结束会话", target="pid=731", executor="DBA", approval="需要且待审批",
                               root_cause_id="RC1", evidence_ids=["E1"], text="由 DBA 结束会话"))
    release = prepare_submission(ledger, raw)
    assert "gate3.action_approval" in {v.rule for v in release.result.violations}


@pytest.mark.parametrize("override", [
    {"action_conditions": []}, {"action_conditions": ["应用未响应时不得由 DBA 结束会话"]},
    {"action_conditions": ["仅应用无响应时由 DBA 结束会话，无须审批"]}, {"versions": ["7.0.*"]},
    {"action_conditions": ["仅应用无响应时由 DBA 结束会话的日志采集"]},
    {"action_conditions": ["仅应用无响应时由 DBA 结束备份"]},
    {"superseded_by": "S2-20251120"}, {"anti_patterns": ["一律禁止断开数据库会话"]},
])
def test_historical_decision_or_inapplicable_source_never_creates_a_fallback(override):
    ledger = sample("idle in transaction", case={**CASE, "action": "当时由 DBA 结束会话", **override})
    assert not any(choice.get("conditional_fallbacks") for choice in action_candidates(ledger))


def test_explicit_runbook_conditions_and_pool_reset_keep_their_scope():
    source = "只有应用侧回收失败时，经审批由 DBA 人工结束会话，并配合重置连接池"
    rule = {**RULE, "action_conditions": ["仅限业务低峰", source]}
    ledger = sample("idle in transaction", rule=rule, case={**CASE, "action_conditions": []})
    option, = action_candidates(ledger)[0]["conditional_fallbacks"]
    assert option["source_id"] == RULE["id"] and option["source_text"] == source
    assert "低峰" in option["condition"] and "应用侧回收失败" in option["condition"]
    assert option["approval_basis"] == "知识条目及本次处置审批要求" and option["pool_basis"] == "知识条文明示"


def test_negative_historical_outcome_does_not_create_a_pool_reset_recommendation():
    case = {**CASE, "sections": {"最终验证": "连接池未再取到失效连接。"}}
    ledger = sample("idle in transaction", case=case)
    option, = action_candidates(ledger)[0]["conditional_fallbacks"]
    assert not option["pool_action"] and not option["pool_basis"]


def test_selected_plan_counterevidence_also_exposes_shared_symptom_and_actual_scan():
    case = {**CASE, "title": "扫描计划变化", "distinguishing_evidence": "先例使用全表扫描"}
    plan = EvidenceItem("E1", "sqltune.plan", "执行计划使用 Index Scan", metric="observed_plan", objects=("app.items",))
    ledger = replace(sample(case=case, rule=None), items=(plan,))
    judgment = StructuredJudgment.from_dict({
        "status": "confirmed", "root_cause": {"id": "RC1", "primary_object": "app.items", "evidence_ids": ["E1"],
                                              "confirm_check": {"chain_closed_ids": ["E1"]}},
        "kb_adoption": {"not_adopted_reason": "Index Scan", "rejected_precedent_evidence_ids": ["E1"]}})
    comparison, = knowledge_guidance(judgment, ledger)["comparisons"]
    assert comparison["expected"] == case["distinguishing_evidence"] and comparison["observed"] == plan.summary
    assert comparison["similarity"] == "查询执行计划差异" and comparison["evidence_id"] == "E1"
