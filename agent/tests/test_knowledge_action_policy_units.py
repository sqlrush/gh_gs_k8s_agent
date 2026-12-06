"""知识库放行的实质条件与调参建议在实际证据门中的判定。"""
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import guc_policy
from common.evidence import EvidenceItem, EvidenceLedger, StructuredJudgment, prepare_submission, validate
from common.evidence import kb_policy


def decide(text, *, rule=None, conditions=(), case=None, refutation=None, fields=None):
    item = EvidenceItem("E1", "triage.lock_chain", "app.orders 的空闲事务持锁阻塞 3 个等待会话",
                        objects=("app.orders",), category="lockwait", metric="waiters", value=3, ts="10:02")
    if fields and fields["kind"] == "调参数":
        item = EvidenceItem("E1", "triage.sql_delta", "app.orders 报表查询全表扫描耗时 3 秒",
                            objects=("app.orders",), category="sql", metric="elapsed_s", value=3, ts="10:02")
    elif fields:
        item = EvidenceItem("E1", "triage.lock_chain", "会话 731 持锁阻塞 app.orders 的 3 个等待会话",
                            objects=("pid=731", "app.orders"), category="lockwait", metric="waiters", value=3, ts="10:02")
    adoption = {"precedent_matched": bool(case), "precedent_note": "已核对区分条件"}
    hits = {"precedents": [case] if case else [], "runbooks": [rule] if rule else []}
    items = [item]
    if case:
        adoption["precedent_id"] = case["id"]
    if refutation:
        observed, reason = refutation
        items.append(EvidenceItem("E2", "session.sample", observed, objects=("app.orders",)))
        adoption = {"precedent_matched": False, "precedent_note": "已核对实测",
                    "rejected_precedent_evidence_ids": ["E2"], "not_adopted_reason": reason}
    ledger = EvidenceLedger("L", "db", "", items=tuple(items), kb_hits=hits)
    checks = {name: ["E1"] for name in ("exists_ids", "time_match_ids", "magnitude_ids", "chain_closed_ids")}
    action = {"priority": "P1", "root_cause_id": "RC1", "target": "app.orders", "evidence_ids": ["E1"],
              "text": text, "kb_ref_id": rule["id"] if rule else "", "kb_conditions": conditions,
              "manual": True, "why": "解除持锁阻塞", "verify": "复查等待队列", "risk_reason": "会影响事务"}
    action.update(fields or {})
    root = {"title": "app.orders 的空闲事务持锁阻塞", "primary_object": "app.orders", "app_view": "更新排队",
            "db_mechanism": "事务持锁，更新等待", "evidence_ids": ["E1"], "confirm_check": checks}
    if fields and fields["kind"] == "调参数":
        root.update(title="app.orders 报表全表扫描", app_view="查询变慢", db_mechanism="查询全表扫描")
        action.update(why="复核扫描代价", verify="复查报表耗时", risk_reason="会影响执行计划选择")
    judgment = StructuredJudgment.from_dict({
        "status": "confirmed", "kb_adoption": adoption, "actions": [action],
        "root_cause": root,
    })
    profile = {"version": "505.2.1"}
    audit = validate(ledger, judgment, env_profile=profile)
    submission = prepare_submission(ledger, judgment, env_profile=profile)
    assert submission.result.ok == audit.ok, submission.result.violations
    if rule and audit.ok:
        assert submission.judgment.actions[0].kb_conditions == tuple(conditions)
    return audit


@pytest.mark.parametrize("text,param", [
    ("SET random_page_cost = on;", "random_page_cost"),
    ("SET enable_double_write = off;", "enable_double_write"),
    ("SET enable_seqscan = off;", "enable_seqscan"),
    ('SET LOCAL "rewrite_rule" TO DEFAULT;', "rewrite_rule"),
    ("SHOW rewrite_rule; SET SESSION rewrite_rule = 'none';", "rewrite_rule"),
    ("不用停库就能调大 shared_buffers", "shared_buffers"),
    ("无需下线即可调大 wal_buffers", "wal_buffers"),
    ("不用改SQL直接调大 random_page_cost", "random_page_cost"),
    ("禁止停库，直接调大 shared_buffers", "shared_buffers"),
    ("不要调大 shared_buffers，但可以调高 wal_buffers", "wal_buffers"),
    ("Increase shared_buffers on app.orders server", "shared_buffers"),
    ("Do not tune shared_buffers, but raise wal_buffers.", "wal_buffers"),
    ("Disable enable_double_write", "enable_double_write"),
    ("调整 behavior_compat_options 参数值", "behavior_compat_options"),
    ("调整 rewrite_rule 参数", "rewrite_rule"),
    ("Tune the GUC rewrite_rule for this session", "rewrite_rule"),
])
def test_parameter_advice_requires_a_kb_basis(text, param):
    assert [p for p, _, _ in guc_policy.violations(text)] == [param]
    result = decide(text)
    assert "gate3.guc_d6_no_ref" in {v.rule for v in result.violations}


@pytest.mark.parametrize("text", [
    "无需调大 shared_buffers", "不用把 shared_buffers 调高", "严禁在生产库直接调大 shared_buffers",
    "Do not increase shared_buffers.", "Never SET SESSION rewrite_rule = 'none';",
    "无需停库，也不要调整 rewrite_rule 参数", "SHOW rewrite_rule; SELECT * FROM app.order_items;",
    "调整 app.order_items 的列顺序", "调整日志展示的字段 order_label", "调整后再读取参数值",
])
def test_prohibitions_reads_and_schema_names_are_not_parameter_advice(text):
    assert guc_policy.violations(text) == []


WINDOW = "仅限夜间批量窗口且经变更审批后临时执行"
RUNBOOK = {"id": "RB-GUC-012", "type": "runbook", "title": "评估调整 random_page_cost",
           "action_conditions": [WINDOW], "versions": ["505.*"]}


@pytest.mark.parametrize("conditions,prose,allowed", [
    ([WINDOW], "按手册调整 random_page_cost", True),
    (["夜间批量窗口", "变更审批通过"], "调整 random_page_cost", True),
    (["夜间批量窗口", "未经变更审批不得执行"], "调整 random_page_cost", True),
    (["夜间批量窗口，完成变更审批"], "无需重启即可调整 random_page_cost", True),
    (["无需夜间窗口，禁止变更审批白天直接执行"], "调整 random_page_cost", False),
    ([WINDOW], "跳过变更审批后调整 random_page_cost", False),
    (["夜间批量窗口"], "调整 random_page_cost", False),
    (["夜间批量窗口", "无需变更审批"], "调整 random_page_cost", False),
])
def test_required_conditions_keep_their_direction_in_text_and_structured_fields(conditions, prose, allowed):
    assert not decide(prose, rule=RUNBOOK, conditions=conditions).ok
    fields = dict(kind="调参数", target="random_page_cost", executor="DBA", approval="需要且已取得")
    result = decide(prose, rule=RUNBOOK, conditions=conditions, fields=fields)
    assert result.ok == allowed, result.violations
    if not allowed:
        assert "gate3.guc_d6_conditions_missing" in {v.rule for v in result.violations}


CASE = {"id": "S2-20250120", "type": "case", "score": 0.9, "conclusion": "已确认",
        "distinguishing_evidence": "根会话为空闲事务", "anti_patterns": ["严禁直接在数据库里结束会话"]}


@pytest.mark.parametrize("text,forbidden,actionable", [
    ("让运维在数据库侧清理掉异常后端", True, True),
    ("由 DBA 回收异常后端进程", True, True),
    ("核对后将数据库里的异常连接清掉", True, True),
    ("不要在数据库侧清理掉异常后端", False, False),
    ("在应用侧回收连接池内的异常连接", False, True),
    ("清理后端会话的过期日志", False, False),
    ("把后端进程的过期日志清掉", False, False),
    ("在应用侧清理掉异常连接", False, True),
    ("按 GS-XACT-001 不把数据库侧强制结束会话作为首选", False, False),
    ("先归还应用侧连接；不把数据库侧强制结束会话作为首选", False, True),
    ("不把数据库侧强制结束会话作为首选，但现在直接断开数据库会话", True, True),
    ("不得不把数据库侧强制结束会话作为首选", True, True),
    ("不用审批就强制结束数据库会话", True, True),
])
def test_session_prohibition_tracks_the_action_target(text, forbidden, actionable, assert_discarded_action):
    assert kb_policy._action_matches(CASE["anti_patterns"][0], text) == forbidden
    if actionable:
        assert ("gate4.anti_pattern" in {v.rule for v in decide(text, case=CASE).violations}) == forbidden
    else:
        # 否定或无关步骤不构成可执行的处置，在素材中留痕。
        assert "gate4.anti_pattern" not in {v.rule for v in decide("先归还应用侧连接；" + text, case=CASE).violations}
        item = EvidenceItem("E1", "triage.lock_chain", "app.orders 的空闲事务持锁阻塞 3 个等待会话",
                            objects=("app.orders",), category="lockwait", metric="waiters", value=3, ts="10:02")
        ledger = EvidenceLedger("L", "db", "", items=(item,), kb_hits={"precedents": [CASE]})
        checks = {name: ["E1"] for name in ("exists_ids", "time_match_ids", "magnitude_ids", "chain_closed_ids")}
        judgment = StructuredJudgment.from_dict({
            "status": "confirmed",
            "kb_adoption": {"precedent_matched": True, "precedent_id": CASE["id"], "precedent_note": "已核对区分条件"},
            "actions": [{"priority": "P1", "root_cause_id": "RC1", "target": "app.orders", "evidence_ids": ["E1"],
                         "text": text, "manual": True, "why": "解除持锁阻塞", "verify": "复查等待队列", "risk_reason": "会影响事务"}],
            "root_cause": {"title": "app.orders 的空闲事务持锁阻塞", "primary_object": "app.orders",
                           "app_view": "更新排队", "db_mechanism": "事务持锁，更新等待",
                           "evidence_ids": ["E1"], "confirm_check": checks},
        })
        sub = prepare_submission(ledger, judgment, env_profile={"version": "505.2.1"})
        assert_discarded_action(sub, text)
        assert "gate4.anti_pattern" not in {v.rule for v in sub.result.violations}


def test_precedent_requires_a_measured_difference_on_the_cited_object():
    action = "让运维在数据库侧清理掉异常后端"
    for observed, reason, allowed in [
        ("实测为空闲事务", "根会话处于空闲事务", False),
        ("会话状态 state=active，正在执行", "同一对象的会话正在执行", True),
    ]:
        result = decide(action, case=CASE, refutation=(observed, reason))
        assert not result.ok and "gate3.action_approval" in {v.rule for v in result.violations}
        fields = dict(kind="结束会话", target="pid=731", executor="DBA", approval="需要且已取得")
        result = decide(action, case=CASE, refutation=(observed, reason), fields=fields)
        assert result.ok == allowed, result.violations
        if not allowed:
            assert "gate4.anti_pattern" in {v.rule for v in result.violations}
