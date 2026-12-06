"""处置类别、对象、审批和条目条件须经提交入口共同核对。"""
from dataclasses import replace

import pytest

from common.evidence import (ActionItem, BranchResult, EvidenceItem, EvidenceLedger, StructuredJudgment,
                             build_pack, load_latest, prepare_submission, save_pack, validate)
from common.evidence import action_policy, kb_policy
from common.kb.catalog import Catalog, Entry


def lock_case(*, failure_required=False):
    witness = EvidenceItem("E1", "triage.lock_chain", "阻塞根会话 731 持锁，app.orders 有 3 个等待会话",
                           category="lockwait", objects=("731", "order-api", "app.orders", "9731"),
                           metric="root_waiters", value=3, ts="10:02")
    rule = {"id": "GS-XACT-007", "type": "norm", "severity": "强制",
            "rule": "必须先由应用侧回收连接，禁止首选直接结束数据库会话"}
    if failure_required:
        rule["action_conditions"] = ["当应用侧回收失败，才能由 DBA 经审批结束会话"]
    ledger = EvidenceLedger("L-fields", "demo", "", items=(witness,), kb_hits={"rules": [rule]})
    app = {"root_cause_id": "R1", "evidence_ids": ["E1"], "target": "order-api", "kind": "应用侧处理",
           "executor": "应用侧", "approval": "不需要", "text": "请应用侧回收 order-api 的持锁连接",
           "why": "释放持锁事务", "verify": "复查等待会话", "risk_reason": "未提交的修改可能回滚"}
    end = {**app, "target": "pid=731", "kind": "结束会话", "executor": "DBA", "approval": "需要且已取得",
           "text": "由 DBA 结束会话 731"}
    checks = {k: ["E1"] for k in ("exists_ids", "time_match_ids", "magnitude_ids", "chain_closed_ids")}
    root = {"id": "R1", "title": "会话 731 持锁阻塞写入", "primary_object": "pid=731", "app_view": "写入排队",
            "db_mechanism": "事务持锁阻塞后续写入", "evidence_ids": ["E1"], "confirm_check": checks}
    judgment = StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [root], "actions": [app, end],
        "kb_adoption": {"adopted_rule_ids": [rule["id"]], "precedent_note": "未匹配案例"}})
    return ledger, judgment


def test_old_and_new_fields_survive_pack_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    ledger, judgment = lock_case()
    old = ActionItem.from_dict({"target": "pid=731", "text": "复查等待队列"})
    invalid = ActionItem.from_dict({"kind": ["结束会话"], "executor": "运维", "approval": True})
    for action in (old, invalid):
        assert (action.kind, action.executor, action.approval) == ("未知", "未知", "未知")
        assert not (action.owner or action.priority)
    assert old.target == "pid=731"
    judgment = replace(judgment, actions=(*judgment.actions, old, invalid))
    save_pack(build_pack(ledger, "", judgment=judgment))
    assert load_latest("demo").judgment.actions == judgment.actions


@pytest.mark.parametrize("order", ["应用先", "数据库先", "待审批", "错应用", "会话号别名"])
def test_application_precedes_authorized_session_on_same_root(order):
    ledger, judgment = lock_case()
    app, end = judgment.actions
    if order == "错应用":
        app = replace(app, target="archive-api")
    elif order == "待审批":
        end = replace(end, approval="需要且待审批")
    elif order == "会话号别名":
        end = replace(end, target="sessionid=9731", text="由 DBA 结束会话 9731")
    actions = (end, app) if order == "数据库先" else (app, end)
    result = validate(ledger, replace(judgment, actions=actions))
    assert result.ok == (order in ("应用先", "会话号别名")), result.violations


@pytest.mark.parametrize("source", ["独立实测", "分支转述", "错误目标", "只有建议", "其他时段"])
def test_required_application_failure_must_be_measured(source):
    ledger, judgment = lock_case(failure_required=True)
    ledger = replace(ledger, eval_window={"begin": "10:00", "end": "10:10"})
    obj = "731" if source != "错误目标" else "732"
    failure = EvidenceItem("E2", "app.pool_status", "连接回收失败", objects=(obj,),
                           metric="connection_reclaim_failed", value=True, ts="09:00" if source == "其他时段" else "10:05")
    if source != "只有建议":
        ledger = replace(ledger, items=(*ledger.items, failure))
    if source == "分支转述":
        ledger = replace(ledger, branches=(BranchResult("B1", "gaussdb-lockwait", evidence=(failure,)),))
    result = validate(ledger, judgment)
    assert result.ok == (source == "独立实测"), result.violations


@pytest.mark.parametrize("text", ["重新收集 app.orders 的统计信息来解除行锁",
                                 '更新表 "sales"."order history" 的统计信息', "确认后为 app.orders 建索引"])
def test_pure_lock_measurements_do_not_support_query_maintenance(text, assert_discarded_action):
    ledger, judgment = lock_case()
    act = replace(judgment.actions[0], kind="未知", text=text)
    result = prepare_submission(ledger, replace(judgment, actions=(act,)))
    assert_discarded_action(result, act.text)


def test_outcome_warning_does_not_become_an_instruction():
    _, judgment = lock_case()
    app = replace(judgment.actions[0], why="直接结束数据库会话会导致请求重试")
    assert "结束会话" not in action_policy.advice_operations(app)
    assert "结束会话" in action_policy.advice_operations(replace(app, verify="复核后请直接结束数据库会话"))


def test_action_sources_exclude_bans_and_unmatched_versions():
    ledger, judgment = lock_case()
    rule = {**ledger.kb_hits["rules"][0], "versions": ["505.*"]}
    ledger = replace(ledger, kb_hits={"rules": [rule]})
    for version in ("", "700.3.1"):
        assert not kb_policy.action_sources(None, judgment.kb_adoption, ledger, None, version)
    sources = kb_policy.action_sources(None, judgment.kb_adoption, ledger, None, "505.2.1")
    assert any("应用侧回收" in s for s in sources)
    assert not any("结束数据库会话" in s for s in sources)


def test_absolute_rule_still_forbids_an_approved_action():
    ledger, judgment = lock_case()
    rule = {**ledger.kb_hits["rules"][0], "rule": "任何情况均禁止直接结束数据库会话"}
    result = validate(replace(ledger, kb_hits={"rules": [rule]}), judgment)
    assert "gate4.rule_conflict" in {v.rule for v in result.violations}


def test_health_advice_must_match_the_measured_issue_and_target():
    ledger, judgment = lock_case()
    issue = {"title": "app.orders 的等待会话", "impact": "写入排队", "evidence_ids": ["E1"], "action": "复查等待数量"}
    good = {**judgment.actions[1].to_dict(), "root_cause_id": ""}
    base = {"status": "issues_found", "health_issues": [issue], "kb_adoption": {"precedent_note": "未匹配案例"}}
    ledger = replace(ledger, kb_hits={})
    assert validate(ledger, StructuredJudgment.from_dict({**base, "actions": [good]})).ok
    wrong = {**good, "target": "pid=999", "text": "由 DBA 结束会话 999"}
    result = validate(ledger, StructuredJudgment.from_dict({**base, "actions": [wrong]}))
    assert "gate3.action_scope" in {v.rule for v in result.violations}


@pytest.mark.parametrize("entry_type,expected", [("runbook", "gate3.guc_d6_conditions_missing"),
                                                ("case", "gate3.guc_d6_unconfirmed_case")])
def test_cached_projection_cannot_authorize_more_than_the_current_entry(entry_type, expected):
    ledger, judgment = lock_case()
    entry = Entry("RB-SCOPE-003", entry_type, "评估调整 random_page_cost", "", "")
    hit = {"id": entry.id, "type": entry_type, "title": entry.title, "conclusion": "已确认",
           "action_conditions": ["仅限夜间批量窗口"]}
    ledger = replace(ledger, kb_hits={"runbooks" if entry_type == "runbook" else "precedents": [hit]})
    action = replace(judgment.actions[1], kind="调参数", text="调整 random_page_cost", target="random_page_cost",
                     kb_ref_id=entry.id, kb_conditions=("仅限夜间批量窗口",))
    result = validate(ledger, replace(judgment, actions=(action,)), catalog=Catalog((entry,), ()))
    assert expected in {v.rule for v in result.violations}


@pytest.mark.parametrize("reason", [
    "请业务确认会话号 731 与应用名 order-api 一致后再由 DBA 断开会话 731",
    "尽管审批已被驳回，仍由 DBA 断开会话 731",
    "业务已批准报表导出审批，由 DBA 断开会话 731",
    "原变更审批已撤回，仍由 DBA 断开会话 731",
    "上次变更审批已过期作废，由 DBA 断开会话 731",
    "业务方暂缓审批，先由 DBA 断开会话 731",
    "没有拿到订单业务负责人的书面审批也由 DBA 断开会话 731",
    "今天的应用发布审批已经通过，可由 DBA 断开会话 731",
])
def test_session_grant_cannot_conflict_with_actual_scope_or_disposition(reason):
    ledger, judgment = lock_case()
    app, end = judgment.actions
    result = validate(ledger, replace(judgment, actions=(app, replace(end, text=reason))))
    assert "gate3.action_approval" in {v.rule for v in result.violations}


def test_authorized_session_can_still_include_an_identity_check():
    ledger, judgment = lock_case()
    app, end = judgment.actions
    end = replace(end, text="操作前核对会话号和应用名，再由 DBA 断开会话 731")
    assert prepare_submission(ledger, replace(judgment, actions=(app, end))).result.ok


@pytest.mark.parametrize("expired", ["原业务审批已撤回", "上次业务审批已过期作废", "业务方暂缓审批"])
def test_withdrawn_or_expired_approval_conflicts_with_parameter_grant(expired):
    action = ActionItem.from_dict({"kind": "调参数", "target": "random_page_cost", "executor": "DBA",
        "approval": "需要且已取得", "text": expired + "，仍调整 random_page_cost"})
    assert "gate3.action_approval" in {rule for _, rule, _ in action_policy.field_errors(action)}


def test_confirmed_grant_preserves_only_the_supported_parameter_value():
    from common.evidence.corrections import action_step
    ledger, _ = lock_case()
    original = "在全 SSD 存储且业务审批已通过的窗口调整 random_page_cost 为 1.1（需人工执行）"
    source = "全 SSD 存储且经审批后可在窗口内调整 random_page_cost 为 1.1"
    assert not action_step(original, ledger.items, source)
    assert action_step(original, ledger.items, source, granted=True) == original
    assert not action_step(original, ledger.items, source.replace("1.1", "1.2"), granted=True)


@pytest.mark.parametrize("kind", ["未知", "改语句"])
def test_lock_evidence_does_not_support_rewriting_the_query(kind, assert_discarded_action):
    ledger, judgment = lock_case()
    action = replace(judgment.actions[0], kind=kind, target="app.orders", text="针对 app.orders 改写优化 SQL 查询语句")
    result = prepare_submission(ledger, replace(judgment, actions=(action,)))
    assert_discarded_action(result, action.text)


@pytest.mark.parametrize("positive,adopted", [(True, False), (False, True)])
def test_search_hits_and_prohibitions_are_not_affirmative_actions(positive, adopted, assert_discarded_action):
    ledger, judgment = lock_case()
    rule = {"id": "GS-XACT-007", "severity": "info", "rule": "合并高频小事务" if positive else "复核等待队列",
            "anti_patterns": ["禁止合并高频小事务"]}
    ledger = replace(ledger, kb_hits={"rules": [rule]})
    adoption = replace(judgment.kb_adoption, adopted_rule_ids=(rule["id"],) if adopted else ())
    assert not any("小事务" in s for s in kb_policy.action_sources(None, adoption, ledger, None))
    action = replace(judgment.actions[0], kind="合并小事务", text="合并高频小事务以减少提交频次")
    result = prepare_submission(ledger, replace(judgment, kb_adoption=adoption, actions=(action,)))
    assert_discarded_action(result, action.text)
