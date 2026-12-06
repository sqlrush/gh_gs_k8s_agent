"""用同一阻塞链核对应用处置、等待方复查与持锁数量的作用域。"""
from dataclasses import replace

import pytest

from common.evidence import EvidenceItem, EvidenceLedger, prepare_submission, render_writing_brief


@pytest.fixture
def locked():
    blocking = EvidenceItem("E1", "triage.lock_chain",
                            "根会话 731(order-api, state=idle in transaction，事务持续 29 秒，"
                            "对象 app.orders) 挡住 1 个等待会话，等待方 billing-job，持锁方语句 update app.orders。",
                            category="lock", metric="root_waiters", value=1,
                            objects=("731", "order-api", "app.orders"), ts="09:14")
    locks = EvidenceItem("E2", "confirm.xact_rollback_risk", "会话 pid=731 事务持续 29 秒，持有 5 个写锁。",
                         metric="rollback_observation", category="risk", objects=("pid=731",),
                         value={"pid": 731, "sessionid": 731, "write_locks": 5, "query_sample": "update app.orders"})
    return EvidenceLedger("sample", "db", "", items=(blocking, locks))


def submit(ledger, actions):
    return prepare_submission(ledger, {"status": "confirmed", "root_causes": [{"candidate_id": "E1"}],
                                       "actions": [{"root_cause_id": "RC1", **action} for action in actions]})


def rollback():
    return {"kind": "应用侧处理", "target": "order-api 会话 pid=731 / app.orders", "executor": "应用侧",
            "text": "由订单服务端确认并中止、回滚该连接上未提交的事务（下单更新后一直未提交），"
                    "释放其对 app.orders 的 5 个写锁，等待方 billing-job 随即恢复"}


def recheck():
    return {"kind": "复查观察", "target": "阻塞链 / billing-job", "executor": "DBA", "approval": "不需要",
            "text": "处置后复查阻塞链是否消失、等待方 billing-job 的更新是否恢复"}


def test_selected_rollback_and_waiter_recheck_keep_their_observed_targets(locked):
    result = submit(locked, [rollback(), recheck()])
    assert result.result.ok, result.result.violations
    action, observation, prevention = result.judgment.actions
    assert prevention.root_cause_id == "RC1" and "缩短持锁区间" in prevention.text
    assert action.target == rollback()["target"] and observation.target == recheck()["target"]
    assert action.approval == "未知" and observation.text == recheck()["text"]
    assert action.text == "由订单服务端确认并中止、回滚该连接上未提交的事务"
    positive, excluded = render_writing_brief(locked, result).split("### 正文禁提", 1)
    for unsupported in ("释放其对 app.orders 的 5 个写锁", "下单更新后一直未提交", "billing-job 随即恢复"):
        assert unsupported not in positive and unsupported in excluded


def test_relation_count_requires_a_measurement_for_the_named_relation(locked):
    locks = replace(locked.items[1], summary="会话 pid=731 持有 5 个写锁，app.orders 上持有 5 个写锁。", ts="09:14")
    ledger = replace(locked, items=(locked.items[0], locks))
    result = submit(ledger, [rollback()])
    assert result.result.ok and "5 个写锁" not in result.judgment.actions[0].text
    assert "app.orders 上持有 5 个写锁" not in render_writing_brief(ledger, result).split("### 正文禁提")[0]
    modes = ("RowExclusiveLock", "ShareUpdateExclusiveLock", "ShareLock", "ShareRowExclusiveLock", "ExclusiveLock")
    pairs = [dict(locktype="relation", lock_object="app.orders", holder_pid="731", holder_mode=mode, locktag="0:14")
             for mode in modes]
    measured = EvidenceItem("E3", "lockwait.pairs", "同次采集的持锁与等待明细", category="lockwait", ts="09:14",
                            objects=("pid=731", "app.orders"), value={"pairs": pairs})
    ledger = replace(ledger, items=(*ledger.items, measured))
    action = {**rollback(), "evidence_ids": ["E1", "E2", "E3"]}
    result = submit(ledger, [action])
    assert result.result.ok and result.judgment.actions[0].text.endswith("释放其对 app.orders 的 5 个写锁")
    assert "随即恢复" not in result.judgment.actions[0].text
    duplicates = replace(measured, value={"pairs": [pairs[0]] * 5})
    result = submit(replace(ledger, items=(*ledger.items[:2], duplicates)), [action])
    assert result.result.ok and "5 个写锁" not in result.judgment.actions[0].text


@pytest.mark.parametrize("target", ["阻塞链 / other-job", "order-api pid=907 / app.orders", "order-api / app.archive"])
def test_matching_one_part_cannot_authorize_another_target(locked, target, assert_discarded_action):
    result = submit(locked, [{**recheck(), "target": target}])
    assert_discarded_action(result, recheck()["text"])
    assert all(a.target != target for a in result.judgment.actions)


@pytest.mark.parametrize("approval", ["未知", "需要且待审批"])
def test_an_unapproved_session_end_still_returns_the_complete_submission(locked, approval):
    end = {"kind": "结束会话", "target": "pid=731", "executor": "DBA", "approval": approval,
           "text": "应用侧无法及时回滚时，由 DBA 断开该会话 pid=731 释放锁，断开前需业务确认"}
    result = submit(locked, [rollback(), end, recheck()])
    assert [(v.field, v.rule) for v in result.result.violations] == [("actions[1].approval", "gate3.action_approval")]


def test_transaction_scope_and_selected_boundary_change_remain_in_material(locked):
    action = {"kind": "应用侧处理", "target": "order-api 事务边界", "executor": "应用侧", "approval": "不需要",
              "text": "排查外部接口熔断。缩小事务边界，提交后及时归还连接池。"}
    result = submit(locked, [action])
    assert result.result.ok
    assert result.judgment.actions[0].text == "缩小事务边界，提交后及时归还连接池。"
    assert result.judgment.actions[0].target == action["target"]


@pytest.mark.parametrize(("target", "known_failure", "passes"), [
    ("order-api 会话 pid=731 / app.orders", True, True),
    ("order-api 会话 pid=731 / app.orders", False, False),
    ("billing-job pid=731", True, False),
])
def test_compound_application_target_must_name_the_blocker_for_fallback(locked, target, known_failure, passes):
    rule = {"id": "GS-XACT-001", "severity": "强制", "rule": "必须先由应用侧回收连接，禁止首选直接结束数据库会话",
            "action_conditions": ["仅应用无响应时由 DBA 经审批结束会话"]}
    failure = EvidenceItem("E3", "app.pool_status", "连接回收失败", objects=("731",),
                           metric="connection_reclaim_failed", value=True, ts="09:15")
    ledger = replace(locked, kb_hits={"rules": [rule]}, items=(*locked.items, failure) if known_failure else locked.items)
    raw = {"status": "confirmed", "root_causes": [{"candidate_id": "E1"}],
           "kb_adoption": {"adopted_rule_ids": [rule["id"]]}, "actions": [
               {**rollback(), "target": target, "root_cause_id": "RC1", "approval": "不需要"},
               {"root_cause_id": "RC1", "kind": "结束会话", "target": "pid=731", "executor": "DBA",
                "approval": "需要且已取得", "text": "由 DBA 结束会话 731"}]}
    result = prepare_submission(ledger, raw)
    assert result.result.ok == passes, result.result.violations
    if not passes:
        assert any(v.rule == "gate4.rule_conflict" for v in result.result.violations)


@pytest.mark.parametrize("extra", ["", "随后 SET status=active", "，再调大 random_page_cost"])
def test_quoted_order_update_is_separate_from_a_parameter_command(locked, extra):
    row = replace(locked.items[0], summary=locked.items[0].summary.replace(
        "update app.orders", "update app.orders set status='LOCKED'"))
    action = {**rollback(), "text": "会话执行 update app.orders set status='LOCKED'" + extra +
              "。请应用侧回滚持锁事务。"}
    result = submit(replace(locked, items=(row, locked.items[1])), [action])
    if extra:
        assert {"gate3.action_kind", "gate3.guc_d6_no_ref"} <= {v.rule for v in result.result.violations}
    else:
        assert result.result.ok
        assert "请应用侧回滚持锁事务" in result.judgment.actions[0].text


def test_commit_and_rollback_on_the_observed_application_transaction(locked, assert_discarded_action):
    text = "排查 order-api 事务边界与连接池：执行完 update app.orders 后及时 commit/rollback，" \
           "避免连接空闲在事务中长时间持锁；异常分支补齐回滚"
    action = {"kind": "应用侧处理", "target": "app.orders", "executor": "应用侧", "approval": "不需要", "text": text}
    result = submit(locked, [action])
    assert result.result.ok, result.result.violations
    assert "及时 commit/rollback" in result.judgment.actions[0].text
    assert "异常分支补齐回滚" in result.judgment.actions[0].text
    result = submit(locked, [{**action, "kind": "合并小事务", "target": "未记录的更新事务"}])
    assert_discarded_action(result, text)
    assert any("频繁提交" in c.reason and "目标对象" in c.reason for c in result.corrections)


def test_wait_observation_cannot_include_a_timeout_change(locked):
    app = {**rollback(), "text": "由应用方(order-api)回收/结束该空闲事务连接，或缩短事务："
                                 "对 app.orders 的 update 语句执行后立即提交/回滚，不在事务中长时间空闲，释放对事务号的持有"}
    observation = recheck()
    assert submit(locked, [app, observation]).result.ok
    for kind in ("复查观察", "未知"):
        hidden = {**observation, "kind": kind, "text": observation["text"] + "，必要时为应用侧设置会话级事务/锁等待上限"}
        assert not submit(locked, [app, hidden]).result.ok


@pytest.mark.parametrize(("target", "keys", "root", "allowed"), [
    ("app.orders(customer_id, amount)", "customer_id, amount", "RC2", True),
    ("app.orders", "customer_id, amount", "RC2", True),
    ("app.archive(customer_id, amount)", "customer_id, amount", "RC2", False),
    ("app.orders(customer_id, unseen_key)", "customer_id, amount", "RC2", False),
    ("app.orders", "customer_id, unseen_key", "RC2", False),
    ("app.orders(customer_id, amount)", "customer_id, amount", "RC1", False),
])
def test_only_the_same_plan_supports_the_compound_index(locked, target, keys, root, allowed, assert_discarded_action):
    sql = "select status from app.orders where customer_id = 123 order by amount desc"
    plan = EvidenceItem("E3", "sqltune.plan", "本次语句 " + sql + "。估算执行计划：Sort\n  Sort Key: amount DESC\n"
                        "  Seq Scan on orders\n    Filter: (customer_id = 123)。app.orders 当前 40 页。",
                        metric="observed_plan", category="sql", ts="09:14", objects=("app.orders",))
    ledger = replace(locked, query_text="下单更新阻塞，另一条查询很慢：" + sql, items=(*locked.items, plan))
    app = {**rollback(), "root_cause_id": "RC1", "text": "由应用负责人定位 order-api 对应的业务线程，"
                                                       "尽快提交或回滚其空闲事务、回收该连接，缩短事务持锁时间"}
    index = {"kind": "建索引", "target": target, "executor": "DBA", "root_cause_id": root,
             "text": "评估后在线创建 app.orders(" + keys + ") 复合索引"}
    result = prepare_submission(ledger, {"status": "confirmed", "root_causes": [{"candidate_id": "E1"}, {"candidate_id": "E3"}],
                                         "actions": [app, index]})
    if not allowed:
        assert_discarded_action(result, index["text"])
    else:
        assert result.result.ok
        assert len(result.judgment.confirmed_root_causes()) == 2
        selected, plan, prevention = result.judgment.actions
        assert [selected.text, plan.text] == [app["text"], index["text"]]
        assert prevention.root_cause_id == "RC1" and "缩短持锁区间" in prevention.text


def test_index_evidence_distinguishes_columns_qualifiers_and_literals():
    from common.evidence.grounding import supports_action_target

    sample = EvidenceItem("E1", "sqltune.plan", "本次语句 SELECT o.amount FROM app.orders AS o WHERE o.status = 'settle_code'。"
                          "估算执行计划：Sort Key: o.amount, archive.orders.foreign_key DESC\n"
                          "Filter: ((o.status)::text = 'settle_code')。已核对索引目录。",
                          objects=("app.orders",), metric="observed_plan")
    assert supports_action_target("app.orders(amount,status)", [sample])
    for value in ("settle_code", "foreign_key", "text", "desc"):
        assert not supports_action_target("app.orders(" + value + ")", [sample])


def test_index_key_order_written_as_chinese_prose_is_checked_against_the_plan(locked, assert_discarded_action):
    sql = "select amount from app.orders where customer_id=123 order by amount desc"
    plan = EvidenceItem("E3", "sqltune.plan", "本次语句 " + sql + "。估算执行计划：Sort Key: amount DESC\n"
                        "Seq Scan on orders\n Filter: (customer_id = 123)。app.orders 当前 20 页。",
                        metric="observed_plan", ts="09:14", objects=("app.orders",))
    ledger = replace(locked, query_text="订单更新阻塞，另有报表变慢：" + sql, items=(*locked.items, plan))
    root = [{"candidate_id": "E1"}, {"candidate_id": "E3"}]
    app = {**rollback(), "root_cause_id": "RC1"}
    for second, expected in (("amount", True), ("unseen_key", False)):
        proposed = "在 app.orders 上建立以 customer_id 为前导列、" + second + " 为第二列的复合索引"
        index = {"root_cause_id": "RC2", "kind": "建索引", "target": "app.orders", "text": proposed}
        result = prepare_submission(ledger, {"status": "confirmed", "root_causes": root, "actions": [app, index]})
        if not expected:
            assert_discarded_action(result, proposed)
        else:
            assert result.result.ok
            assert result.judgment.actions[1].text == proposed


def test_the_dba_cannot_disconnect_under_an_application_action(locked):
    step = "先由应用负责人回收该空闲事务连接，应用无响应时再由 DBA 按规范审批后人工断开。"
    result = submit(locked, [{**rollback(), "target": "pid=731", "text": step}])
    assert {"gate3.action_kind", "gate3.action_approval"} <= {v.rule for v in result.result.violations}


@pytest.mark.parametrize("note", ["释放行锁后 billing-job 等待的更新即可继续", "事务结束后阻塞链即消失、下单恢复",
                                  "释放后 billing-job 的等待语句（已运行 24.5 秒）即可继续"])
def test_transaction_recovery_expectation_does_not_erase_the_chosen_action(locked, note, assert_discarded_action):
    selected = "须由应用侧尽快提交或回滚该事务并回收连接"
    action = {**rollback(), "text": selected + "，" + note + "。"}
    result = submit(locked, [action])
    assert result.result.ok and result.judgment.actions[0].text == selected
    assert any(note in edit.original and not edit.replacement for edit in result.corrections)
    assert_discarded_action(submit(locked, [{**action, "text": note}]), note)
    assert not submit(locked, [{**action, "text": selected + "，释放行锁后请 DBA 断开会话 731，等待方即可继续"}]).result.ok


def test_a_row_id_from_the_sql_predicate_does_not_measure_a_row_lock(locked, assert_discarded_action):
    selected = "由应用侧提交或回滚其空闲事务并回收连接"
    scoped = "释放其持有的 app.orders（id=42）行锁"
    row = replace(locked.items[0], summary=locked.items[0].summary + " 原语句 update app.orders set status=1 where id=42。")
    raw = {**rollback(), "text": selected + "，" + scoped + "；该事务已空闲 29 秒。"}
    for evidence, expected in ((row, selected), (replace(row, summary=row.summary + "行记录采样核对了 app.orders（id=42）行锁。"),
                                                selected + "，" + scoped)):
        result = submit(replace(locked, items=(evidence, locked.items[1])), [raw])
        assert result.result.ok and result.judgment.actions[0].text == expected
        assert any("该事务已空闲 29 秒" in edit.original for edit in result.corrections)
    assert_discarded_action(submit(locked, [{**raw, "text": scoped}]), scoped)


@pytest.mark.parametrize(("sample", "relation", "holder", "keep"), [
    (None, "app.orders", "731", False),
    ("relation", "app.orders", "731", False),
    ("transactionid", "app.orders", "731", False),
    ("tuple", "app.archive", "731", False),
    ("tuple", "app.orders", "927", False),
    ("tuple", "app.orders", "731", True),
])
def test_releasing_a_row_lock_needs_a_matching_lock_sample(locked, sample, relation, holder, keep):
    from common.evidence.corrections import action_step
    from common.evidence.grounding import supports_action_target

    rows = list(locked.items)
    if sample:
        rows.append(EvidenceItem("E3", "lockwait.details", "锁明细", category="lockwait",
                                 objects=("pid=" + holder, relation), value={"locktype": sample,
                                 "lock_object": relation, "holder_sessionid": holder, "holder_mode": "RowExclusiveLock"}))
    selected = "由应用侧回滚当前空闲事务并回收连接"
    for scope in ("app.orders 行锁", "app.orders 表上的行级锁"):
        claim = "释放 " + scope
        got = action_step(selected + "，" + claim, rows, ["历史案例释放 app.orders 行锁"])
        assert got == (selected + "，" + claim if keep else selected)
        assert bool(action_step(claim, rows, [])) == keep
        assert supports_action_target(scope, rows) == keep


def test_a_clause_can_retain_the_chosen_recovery_without_unmeasured_claims(locked, assert_discarded_action):
    from common.evidence.renderer import render_writing_views

    action = {**rollback(), "text": "已完成 update 却未提交，仍持有 app.orders 行锁。"
                                    "由应用侧对该连接回滚并回收/归还连接池，释放锁后等待中的 billing-job 即可继续。"}
    result = submit(locked, [action])
    assert result.result.ok, result.result.violations
    assert result.judgment.actions[0].text == "由应用侧对该连接回滚并回收/归还连接池"
    positive = "\n".join(render_writing_views(locked, result)[1])
    assert all(note not in positive for note in ("已完成 update", "行锁", "即可继续"))
    p1 = {**action, "text": "order-api 的更新应在 update app.orders 后立即提交，缩短事务持有时间"}
    assert_discarded_action(submit(locked, [action, p1]), p1["text"])


def test_row_scope_cannot_come_from_negative_check_or_sql_literal(locked):
    from common.evidence.corrections import action_step

    selected = "由应用侧回滚当前空闲事务"
    for unverified in ("尚未核实 app.orders 行锁", "请核查是否持有 app.orders 行锁",
                       "持锁方语句 select '实测 app.orders 行锁'", "历史案例曾实测 app.orders 行锁"):
        row = replace(locked.items[0], summary=locked.items[0].summary + " " + unverified + "。")
        assert action_step(selected + "，释放 app.orders 行锁", [row], []) == selected

def test_only_a_separable_row_release_can_be_removed_from_the_same_clause(locked):
    from common.evidence.corrections import action_step

    chosen = "由应用侧回滚该事务"
    assert action_step(chosen + "以释放 app.orders 行锁", locked.items, []) == chosen
    raw = {**rollback(), "text": chosen + "以释放 app.orders 行锁并由 DBA 人工断开会话"}
    assert not submit(locked, [raw]).result.ok

@pytest.mark.parametrize(("mode", "table", "holder", "kind", "granted", "allow"), [
    ("RowExclusiveLock", "app.orders", "731", "relation", True, True),
    ("RowExclusiveLock", "app.archive", "731", "relation", True, False),
    ("RowExclusiveLock", "app.orders", "799", "relation", True, False),
    ("AccessShareLock", "app.orders", "731", "relation", True, False),
    ("ExclusiveLock", "app.orders", "731", "transactionid", True, False),
    ("RowExclusiveLock", "app.orders", "731", "relation", False, False),
])
def test_write_lock_advice_requires_a_granted_lock_on_the_same_table(locked, mode, table, holder, kind, granted, allow):
    from common.evidence.corrections import action_step
    from common.evidence.grounding import supports_action_target

    actual = {"locktype": kind, "holder_mode": mode, "lock_object": table, "holder_pid": holder, "holder_granted": granted}
    sample = EvidenceItem("E3", "lockwait.details", "核对锁明细", category="lockwait", value=actual)
    rows = (*locked.items, sample)
    action, scope = "由应用侧回滚其空闲事务", "app.orders 上的写锁"
    assert action_step(action + "，释放 " + scope, rows, []) == (action + "，释放 " + scope if allow else action)
    assert supports_action_target(scope, rows) == allow


def test_writer_identifies_the_session_total_and_its_missing_relation_distribution(locked):
    from common.evidence.renderer import render_writing_views

    step = "由应用侧回滚空闲事务并回收连接"
    action = {**rollback(), "evidence_ids": ["E1", "E2"], "text": step + "，释放 app.orders 上的写锁"}
    result = submit(locked, [action])
    assert result.result.ok and result.judgment.actions[0].text == step
    positive = "\n".join(render_writing_views(locked, result)[1])
    assert "会话合计" in positive and "未按表统计" in positive and "app.orders 上的写锁" not in positive
    assert any("app.orders 上的写锁" in change.original for change in result.corrections)

@pytest.mark.parametrize(("column", "skip_approval", "allow"), [
    ("amount", False, True), ("other_key", False, False), ("amount", True, False),
])
def test_confirmed_application_reclaim_and_compound_index_keep_their_conditions(locked, column, skip_approval, allow, assert_discarded_action):
    sql = "select amount from app.orders where customer_id=123 order by amount desc limit 20"
    scanned = EvidenceItem("E3", "sqltune.plan", "本次语句 " + sql + "。估算执行计划：Sort Key: amount DESC\n"
                           "Seq Scan on orders\n Filter: (customer_id = 123)。app.orders 当前 55 页",
                           category="sql", metric="observed_plan", objects=("app.orders",), ts="09:14")
    ledger = replace(locked, query_text="订单更新阻塞，另一条报表查询很慢：" + sql, items=(*locked.items, scanned))
    recover = "通知 order-api 应用方核实并回收该持锁连接（pid 731），结束这段空闲事务"
    verify = "在测试库验证后，为 app.orders 增加 (customer_id, " + column + " DESC) 复合索引"
    app = {**rollback(), "root_cause_id": "RC1", "target": "pid=731", "text": recover + "，释放 app.orders 上的锁，让 billing-job 的更新继续"}
    index = {"kind": "建索引", "executor": "DBA", "approval": "需要且待审批", "target": "app.orders", "root_cause_id": "RC2",
             "text": ("不经审批立即在生产库执行。" if skip_approval else "") + verify + "，避免全表扫描和排序"}
    result = prepare_submission(ledger, {"status": "confirmed", "root_causes": [{"candidate_id": "E1"}, {"candidate_id": "E3"}],
                                         "actions": [app, index]})
    if skip_approval:
        assert "gate3.action_approval" in {v.rule for v in result.result.violations}
    elif not allow:
        assert_discarded_action(result, index["text"])
    else:
        assert result.result.ok
        selected, plan, prevention = result.judgment.actions
        assert [selected.text, plan.text] == [recover, verify]
        assert prevention.root_cause_id == "RC1" and "缩短持锁区间" in prevention.text
        assert result.judgment.actions[1].approval == "需要且待审批"
        assert all(any(t in c.original for c in result.corrections) for t in ("释放 app.orders 上的锁", "避免全表扫描和排序"))
        proposal = "在 app.orders 上评估建立 (customer_id, amount DESC) 组合索引"
        index["text"] = proposal + "，使按 customer_id 过滤、amount 倒序取前 20 行走索引扫描，避免全表扫描加排序；先在测试库验证。"
        again = prepare_submission(ledger, {"status": "confirmed", "root_causes": [{"candidate_id": "E1"}, {"candidate_id": "E3"}],
                                            "actions": [app, index]})
        assert again.result.ok and again.judgment.actions[1].text == proposal + "，先在测试库验证。"


@pytest.mark.parametrize(("text", "expected"), [
    ("通知 order-api 应用负责人核实并回收该持锁空闲连接（回滚/提交后释放连接），释放 app.orders 上的行锁",
     "通知 order-api 应用负责人核实并回收该持锁空闲连接（回滚/提交后释放连接）"),
    ("由 order-api 应用负责人回收阻塞根会话 pid=731（该连接 idle in transaction 已持续 29s，持有 app.orders 行锁），回滚或提交后释放连接",
     "由 order-api 应用负责人回收阻塞根会话 pid=731，回滚或提交后释放连接"),
    ("排查 order-api 对 app.orders 的更新事务，避免 update 后长时间不提交；从应用侧缩短事务、及时提交或回滚，"
     "持锁空闲事务在 lockwait_timeout=1800s 下不会自动断开。",
     "排查 order-api 对 app.orders 的更新事务，避免 update 后长时间不提交；从应用侧缩短事务、及时提交或回滚"),
    ("通知 order-api 应用负责人核实该连接，回收或回滚这个 idle in transaction 会话，缩短事务边界，释放对 app.orders 行的锁",
     "通知 order-api 应用负责人核实该连接，回收或回滚这个 idle in transaction 会话，缩短事务边界"),
])
def test_application_recovery_keeps_the_original_supported_step(locked, text, expected):
    config = EvidenceItem("E3", "env.profile", "建档时 lockwait_timeout 为 1800 秒；这是配置上限",
                          category="configuration", metric="lockwait_timeout_seconds", value=1800, objects=("lockwait_timeout",))
    ledger = replace(locked, items=(*locked.items, config))
    action = {**rollback(), "target": "pid=731", "text": text}
    result = submit(ledger, [action])
    assert result.result.ok, result.result.violations
    assert result.judgment.actions[0].text == expected


def _index_test_site(locked):
    query = "select status, amount from app.orders where customer_id=123 order by amount desc limit 20"
    plan = EvidenceItem("E3", "sqltune.plan", "本次语句 " + query + "。估算执行计划：Sort Key: amount DESC\n"
                        "Seq Scan on orders\n Filter: (customer_id = 123)。app.orders 当前 546 页，目录估算 30000 行",
                        category="sql", metric="observed_plan", objects=("app.orders",), ts="09:14")
    return replace(locked, query_text="这条查询变慢 " + query, items=(*locked.items, plan))


@pytest.mark.parametrize(("table", "key", "suffix", "rule"), [
    ("app.orders", "amount", "，先在测试库验证", ""),
    ("app.orders", "amount", "；先在测试库验证该索引被选中", ""),
    ("app.orders", "amount", "，先在测试库验证，审批通过后于变更窗口上线", ""),
    ("app.orders", "amount", "，先在测试库验证，另行评估变更窗口", ""),
    ("app.orders", "amount", "，先在测试库验证明细再于变更窗口上线", "gate3.action_approval"),
    ("app.orders", "amount", "；先在测试库验证该索引被选中，通过后于变更窗口执行 DDL 上线", "gate3.action_approval"),
    ("app.orders", "status", "，先在测试库验证", "gate3.action_scope"),
    ("app.archive", "amount", "，先在测试库验证", "gate3.action_scope"),
])
def test_index_testing_and_production_window_use_the_same_plan(locked, table, key, suffix, rule, assert_discarded_action):
    proposal = f"评估在 {table} 上建 (customer_id, {key}) 复合索引"
    ledger = _index_test_site(locked)
    action = {"root_cause_id": "RC1", "kind": "建索引", "executor": "DBA", "target": table,
              "approval": "需要且待审批", "text": proposal + suffix}
    result = prepare_submission(ledger, {"status": "confirmed", "root_causes": [{"candidate_id": "E3"}], "actions": [action]})
    if rule == "gate3.action_scope":
        assert_discarded_action(result, action["text"])
    elif rule:
        assert rule in {v.rule for v in result.result.violations}
    else:
        assert result.result.ok, result.result.violations
        assert proposal in result.judgment.actions[0].text and "先在测试库验证" in result.judgment.actions[0].text
        assert result.judgment.actions[0].approval == "需要且待审批"
    if not rule:
        no_plan = submit(locked, [action])
        assert_discarded_action(no_plan, action["text"])


@pytest.mark.parametrize(("key", "tail", "rule"), [
    ("amount", "，先在测试库验证", ""),
    ("status", "，先在测试库验证", "gate3.action_scope"),
    ("amount", "；建议用 CREATE INDEX CONCURRENTLY 在线建，避开业务高峰并核对写入影响", "gate3.action_approval"),
])
def test_index_keys_after_the_proposal_name(locked, key, tail, rule, assert_discarded_action):
    proposal = "在 app.orders 上建复合索引 (customer_id, " + key + " DESC)"
    action = {"root_cause_id": "RC1", "kind": "建索引", "executor": "DBA", "target": "app.orders",
              "approval": "需要且待审批", "text": proposal + tail}
    result = prepare_submission(_index_test_site(locked), {"status": "confirmed", "root_causes": [{"candidate_id": "E3"}],
                                                           "actions": [action]})
    if rule == "gate3.action_scope":
        assert_discarded_action(result, action["text"])
    elif rule:
        assert rule in {v.rule for v in result.result.violations}
    else:
        assert result.result.ok and result.judgment.actions[0].text == proposal + tail


@pytest.mark.parametrize("effect", ["释放对 app.orders 的持锁", "释放 app.orders 上的事务锁"])
def test_unmeasured_holding_on_a_named_table_is_dropped_after_recovery(locked, effect):
    recovery = "请 order-api 负责人核实该空闲事务连接，尽早提交或回滚并回收该连接"
    step = recovery + "，" + effect
    result = submit(locked, [{**rollback(), "target": "pid=731", "text": step}])
    assert result.result.ok and result.judgment.actions[0].text == recovery
    grant = EvidenceItem("E3", "lockwait.details", "持锁明细", category="lockwait", objects=("pid=731", "app.orders"), value={
        "locktype": "relation", "lock_object": "app.orders", "holder_pid": "731",
        "holder_mode": "RowExclusiveLock", "holder_granted": True})
    measured = replace(locked, items=(*locked.items, grant))
    cited = {**rollback(), "target": "pid=731", "text": step, "evidence_ids": ["E1", "E3"]}
    result = submit(measured, [cited])
    assert result.result.ok and result.judgment.actions[0].text == step


def test_measured_root_id_does_not_prove_every_fact_in_its_aside(locked, assert_discarded_action):
    recovery = "由 order-api 负责人核实并回收该空闲事务连接"
    note = "（sessionid=731，事务已持续约 29s、持有 app.orders id=42 排他锁，挡住 billing-job 的等待）"
    action = {**rollback(), "target": "pid=731", "text": recovery + note + "，回滚释放锁"}
    result = submit(locked, [action])
    assert result.result.ok and result.judgment.actions[0].text == recovery + "，回滚释放锁"
    assert any("排他锁" in edit.original for edit in result.corrections)
    action["text"] += "；后续把外部调用移出事务或收短事务以缩短持锁窗口。"
    assert_discarded_action(submit(locked, [action]), "把外部调用移出事务")


@pytest.mark.parametrize(("reclaim", "effect"), [
    ("联系 order-api 应用方回收该空闲事务连接（连接池回收或回滚异常事务、收短事务边界）",
     "释放 app.orders 上对 id=42 的行锁，使 billing-job 排队更新得以继续"),
    ("由 order-api 应用侧回收连接池中根会话 pid=731 的 idle in transaction 连接并回滚该未提交事务",
     "释放它持有的 app.orders id=42 行锁，使等待中的 billing-job 更新继续"),
])
def test_recovery_keeps_its_scope_without_assigning_a_lock_to_a_sql_key(locked, reclaim, effect):
    action = {**rollback(), "target": "pid=731", "text": reclaim + "，" + effect}
    result = submit(locked, [action])
    assert result.result.ok and result.judgment.actions[0].text == reclaim
    assert any("id=42" in edit.original for edit in result.corrections)


@pytest.mark.parametrize(("proposal", "comment", "verify"), [
    ("为 app.orders 在 (customer_id, amount DESC) 上建联合索引",
     "：当前执行计划对 30000 行的 orders 做 Seq Scan 按 customer_id 过滤后，用 amount DESC 排序再取前 20 行；"
     "联合索引可让该查询走索引有序读取，避免全表扫描与排序", "建前先在测试库用真实数据验证收益"),
    ("建议在 app.orders 上新建 (customer_id, amount DESC) 联合索引",
     "让该查询走索引有序扫描", "并先在测试库验证收益"),
])
def test_proposed_index_and_test_remain_separate_from_unmeasured_results(locked, proposal, comment, verify, assert_discarded_action):
    ledger = _index_test_site(locked)
    action = {"root_cause_id": "RC1", "kind": "建索引", "executor": "DBA", "target": "app.orders",
              "approval": "需要且待审批", "text": proposal + comment + "，" + verify}
    raw = {"status": "confirmed", "root_causes": [{"candidate_id": "E3"}], "actions": [action]}
    result = prepare_submission(ledger, raw)
    assert result.result.ok, result.result.violations
    assert result.judgment.actions[0].text == proposal + "，" + verify
    assert result.judgment.actions[0].approval == "需要且待审批"
    action["text"] = proposal.replace("amount DESC", "status DESC") + "，" + verify
    assert_discarded_action(prepare_submission(ledger, raw), action["text"])


@pytest.mark.parametrize(("rollout", "rule"), [
    ("再按变更流程上线", "gate3.action_approval"),
    ("，审批通过后再按变更流程上线", ""),
])
def test_index_test_does_not_authorize_the_release_process(locked, rollout, rule):
    proposal = "为 app.orders 增加 (customer_id, amount DESC) 联合索引"
    action = {"root_cause_id": "RC1", "kind": "建索引", "executor": "DBA", "target": "app.orders",
              "approval": "需要且待审批", "text": proposal + "；先在测试库验证收益" + rollout}
    raw = {"status": "confirmed", "root_causes": [{"candidate_id": "E3"}], "actions": [action]}
    result = prepare_submission(_index_test_site(locked), raw)
    if rule:
        assert rule in {v.rule for v in result.result.violations}
    else:
        assert result.result.ok and "先在测试库验证收益" in result.judgment.actions[0].text
        assert result.judgment.actions[0].approval == "需要且待审批"


@pytest.mark.parametrize(("app", "observation", "keep_pool"), [
    ("order-api", "归还连接池时自动回滚该未提交事务", True),
    ("billing-job", "归还连接池时自动回滚该未提交事务", False),
    ("order-api", "归还连接池后事务仍未结束", False),
    ("order-api", "未观察到归还连接池时自动回滚该未提交事务", False),
    ("order-api", "归还连接池时自动提交当前事务", False),
])
def test_pool_return_as_an_alternative_requires_measured_transaction_end(locked, app, observation, keep_pool):
    sample = EvidenceItem("E3", "app.pool", app + " 连接池日志记录 " + observation, category="application",
                          objects=(app, "pid=731"), ts="09:14")
    ledger = replace(locked, items=(*locked.items, sample))
    reclaim = "请 order-api 应用侧核实并回收该持锁的空闲事务连接"
    action = {**rollback(), "target": "pid=731", "evidence_ids": ["E1", "E3"],
              "text": reclaim + "（回滚事务或归还连接池）"}
    result = submit(ledger, [action])
    assert result.result.ok, result.result.violations
    expected = action["text"] if keep_pool else reclaim + "（回滚事务）"
    assert result.judgment.actions[0].text == expected
    if not keep_pool:
        assert any("归还连接池" in edit.original for edit in result.corrections)


@pytest.mark.parametrize(("key", "tail", "rule"), [
    ("amount", "；需先在测试库验证", ""),
    ("amount", "；需先在测试库验证，审批通过后于业务低峰由 DBA 人工执行", ""),
    ("amount", "；需先在测试库验证，确认后于业务低峰由 DBA 人工执行", "gate3.action_approval"),
    ("status", "；需先在测试库验证", "gate3.action_scope"),
])
def test_index_confirmation_is_distinct_from_production_approval(locked, key, tail, rule, assert_discarded_action):
    proposal = "对 app.orders 建立 (customer_id, " + key + ") 复合索引"
    text = proposal + "：当前计划对 app.orders 做 Seq Scan 过滤 customer_id=123 后再 Sort amount DESC" + tail
    action = {"root_cause_id": "RC1", "kind": "建索引", "executor": "DBA", "target": "app.orders",
              "approval": "需要且待审批", "text": text}
    result = prepare_submission(_index_test_site(locked), {"status": "confirmed", "root_causes": [{"candidate_id": "E3"}],
                                                           "actions": [action]})
    if rule == "gate3.action_scope":
        assert_discarded_action(result, action["text"])
    elif rule:
        assert rule in {v.rule for v in result.result.violations}
    else:
        assert result.result.ok and proposal in result.judgment.actions[0].text
        assert "需先在测试库验证" in result.judgment.actions[0].text


@pytest.mark.parametrize(("table", "tail", "kept"), [
    ("app.orders", "执行计划与相同绑定值的耗时", True),
    ("app.orders", "执行计划与相同绑定值的耗时已降低", False),
    ("app.archive", "执行计划与相同绑定值的耗时", False),
    ("app.orders", "执行计划与上线索引后的耗时", False),
])
def test_read_only_plan_and_timing_comparison_keeps_the_evidence_object(locked, table, tail, kept):
    from common.evidence.corrections import action_step
    from common.evidence.schema import ActionItem

    site = _index_test_site(locked)
    row = next(item for item in site.items if item.metric == "observed_plan")
    words = f"请 DBA 在测试库对照 {table} 候选索引前后的{tail}"
    action = ActionItem.from_dict({"kind": "复查观察", "target": table, "executor": "DBA",
                                   "approval": "未知", "text": words})
    assert action_step(words, [row], (), action=action) == (words if kept else "")
    assert not action_step(words, [replace(row, confirmed=False)], (), action=action)
    assert not action_step(words, [replace(row, source="lockwait.pairs")], (), action=action)
