"""同次父首诊直接锁边限定等待方的只读复查。"""
from dataclasses import replace

import pytest

from common.evidence import ledger
from common.evidence.submission import prepare_submission
from common.triage.pack import collect_triage


def _pair(waiter, wpid, holder, hpid, *, waiter_app="charge-worker", holder_app="order-api"):
    return dict(waiter_sessionid=waiter, waiter_pid=wpid, holder_sessionid=holder, holder_pid=hpid,
                waiter_app=waiter_app, holder_app=holder_app, holder_state="idle in transaction",
                locktype="transactionid", lock_object="", holder_mode="ExclusiveLock", waiter_mode="ShareLock",
                holder_query="update app.orders set state=5", waiter_wait_s=27.5)


def _rows(pairs):
    chain = [dict(sessionid=p["waiter_sessionid"], block_sessionid=p["holder_sessionid"]) for p in pairs]
    return {"lockwait.chain": chain, "lockwait.pairs": pairs, "emergency.snapshot_capture": [
        dict(**x, state="active", client_connection=1) for x in chain]}


def _collect(tmp_path, rows):
    class Runner:
        def run(self, name, values):
            return rows.get(name, [])

    pack = collect_triage(Runner(), query_text="请定位当前业务更新为何阻塞", kb_dir=tmp_path / "absent",
                          detail_dir=tmp_path / "details")
    return ledger.EvidenceLedger.from_dict(ledger.from_triage_pack(pack).to_dict())


def _action(case, target, text=None, kind="复查观察"):
    root = next(i for i in case.items if i.metric == "root_waiters" and i.objects[0] == "20")
    executor = "应用侧" if kind == "应用侧处理" else "DBA"
    return {"status": "confirmed", "root_causes": [{"candidate_id": root.id, "db_mechanism": "空闲事务持锁阻塞后续请求"}],
            "actions": [{"root_cause_id": "RC1", "kind": kind, "priority": "P1", "target": target,
                         "executor": executor, "approval": "已获审批" if kind == "结束会话" else "不需要",
                         "text": text or f"复查锁阻塞链，确认等待会话 {target}(charge-worker) 是否仍等事务号。"}]}


@pytest.mark.parametrize("target,matches", [
    ("pid=21", True), ("sessionid=101", True), ("pid=101", False), ("sessionid=21", False),
    ("pid=22", False), ("sessionid=102", False),
])
def test_parent_collection_supports_only_the_selected_direct_waiters_typed_identity(tmp_path, target, matches, assert_discarded_action):
    source = _rows([_pair("101", "21", "100", "20"), _pair("102", "22", "200", "30")])
    result = _collect(tmp_path, source)
    root = next(i for i in result.items if i.metric == "root_waiters" and "20" in i.objects)
    assert len(root.waiter_pairs) == 1 and not {"21", "101"}.intersection(root.objects)
    assert root.value == 1 and root.waiter_pairs[0]["waiter_app"] == "charge-worker"
    assert root.waiter_pairs[0]["lock_object"] == "" and root.waiter_pairs[0]["locktype"] == "transactionid"
    assert "waiter_wait_s" not in root.waiter_pairs[0] and "app.orders" in root.objects
    submission = prepare_submission(result, _action(result, target))
    if matches:
        assert submission.result.ok
        assert submission.judgment.actions[0].target == target and "是否仍等事务号" in submission.judgment.actions[0].text
    else:
        assert_discarded_action(submission, _action(result, target)["actions"][0]["text"])


@pytest.mark.parametrize("kind,target,text", [
    ("应用侧处理", "pid=21", "由应用侧回滚该等待会话的事务。"),
    ("应用侧处理", "charge-worker连接池", "请 charge-worker 回收连接池。"),
    ("结束会话", "pid=21", "由 DBA 断开该目标等待会话。"),
    ("复查观察", "pid=21", "复查等待会话后回滚其事务。"),
    ("复查观察", "pid=21", "回收 charge-worker 空闲事务后，复查等待链。"),
    ("复查观察", "pid=21", "复查锁阻塞链，确认等待会话 pid=21(other-app) 是否仍等事务号。"),
    ("复查观察", "sessionid=101", "复查锁阻塞链，确认等待会话 pid=101 是否仍等事务号。"),
])
def test_waiter_role_confers_no_mutation_or_extra_subject(tmp_path, kind, target, text, assert_discarded_action):
    case = _collect(tmp_path, _rows([_pair("101", "21", "100", "20")]))
    result = prepare_submission(case, _action(case, target, text, kind))
    if kind == "结束会话":
        assert not result.result.ok and any(v.rule == "gate3.action_scope" for v in result.result.violations)
    else:
        assert_discarded_action(result, text)


def test_lost_changed_compatible_or_unbound_pair_gives_no_waiter_permission(tmp_path, assert_discarded_action):
    pair = _pair("101", "21", "100", "20")
    for different in (dict(waiter_sessionid="0"), dict(holder_sessionid="500"), dict(holder_pid="30"),
                      dict(waiter_mode="AccessShareLock", holder_mode="AccessShareLock")):
        source = _rows([pair])
        source["health.long_xact"] = [dict(sessionid="100", pid="20", state="idle in transaction")]
        source["lockwait.pairs"] = [{**pair, **different}]
        case = _collect(tmp_path, source)
        root = next(r for r in case.items if r.metric == "root_waiters")
        assert not root.waiter_pairs
        assert_discarded_action(prepare_submission(case, _action(case, "pid=21")), "等待会话 pid=21")


def test_branch_self_report_cannot_supply_legacy_or_foreign_parent_roles(tmp_path, assert_discarded_action):
    case = _collect(tmp_path, _rows([_pair("101", "21", "100", "20")]))
    root = next(i for i in case.items if i.metric == "root_waiters")
    old = replace(case, items=tuple(replace(i, waiter_pairs=()) for i in case.items))
    raw = root.to_dict()
    raw["summary"] = "核对 pid=21 等待 pid=20"
    raw["objects"] = ["20", "pid=21"]
    for source in ("triage.lock_chain", "lockwait.pairs"):
        merged = ledger.merge_branch_results(old, [{"id": "B_LOCK", "status": "ok",
                                                     "evidence": [{**raw, "source": source}]}])
        assert not any(r.waiter_pairs for r in merged.items)
        outcome = prepare_submission(merged, _action(merged, "pid=21"))
        assert_discarded_action(outcome, "等待会话 pid=21")


def test_thread_pid_reused_by_an_intermediate_session_requires_the_waiter_sessionid(tmp_path, assert_discarded_action):
    pairs = [_pair("101", "21", "100", "20"), _pair("102", "21", "101", "21")]
    case = _collect(tmp_path, _rows(pairs))
    assert_discarded_action(prepare_submission(case, _action(case, "pid=21")), "等待会话 pid=21")
    assert prepare_submission(case, _action(case, "sessionid=101")).result.ok


def test_waiter_statement_and_locktag_survive_ledger_roundtrip_without_merging_the_clocks(tmp_path):
    from common.evidence.grounding import _wait_times
    from common.evidence.lock_scope import lock_sample_material

    input_pair = {**_pair("101", "21", "100", "20"), "waiter_query": "update app.orders set state=9 where id=42",
                  "locktag": "3c55:0:0:0:0:6"}
    rows = _rows([input_pair])
    rows["health.long_xact"] = [dict(pid="20", state="idle in transaction", xact_age_s="91", state_age_s="17")]
    item = next(r for r in _collect(tmp_path, rows).items if r.metric == "root_waiters")
    text = "\n".join(lock_sample_material(item))
    assert "事务已持续 91.0s" in item.summary and "持锁方已空闲 17.0s" in item.summary
    assert "等待方语句最长已运行 27.5s" in item.summary and not _wait_times([item])
    assert input_pair["waiter_query"] in text and "锁类型 transactionid" in text and "这段时间基本都在等锁" in text
    assert item.waiter_pairs[0]["locktag"] == input_pair["locktag"] and input_pair["locktag"] not in text
    assert "锁记录中的表 app.orders" not in text and "同一行更新冲突" not in text
    assert "语句涉及 app.orders" in item.summary and "没采到等待方语句" not in text


def test_table_and_tuple_lock_objects_belong_to_their_actual_wait_edge(tmp_path):
    from common.evidence.lock_scope import lock_sample_material

    direct = {**_pair("101", "21", "100", "20"), "locktype": "relation", "lock_object": "app.outer_table",
              "locktag": "3:4:0:0:0:0", "waiter_query": "select count(*) from app.outer_table"}
    chain = {**_pair("102", "22", "101", "21"), "locktype": "tuple", "lock_object": "app.inner_table",
             "locktag": "3:9:0:2a:0:5", "waiter_query": "update app.inner_table set v=3 where id=9"}
    item = next(r for r in _collect(tmp_path, _rows([direct, chain])).items if r.metric == "root_waiters")
    lines = lock_sample_material(item)
    assert item.value == 2 and [p["waiter_sessionid"] for p in item.waiter_pairs] == ["101"]
    assert any("阻塞方会话 100" in line and "锁记录中的表 app.outer_table" in line for line in lines)
    assert any("阻塞方会话 101" in line and "锁记录中的表 app.inner_table" in line and
               "元组锁标识 3:9:0:2a:0:5" in line for line in lines)
    assert any("等待方会话 102" in line and chain["waiter_query"] in line for line in lines)
    assert not any("阻塞方会话 100" in line and "app.inner_table" in line for line in lines)


@pytest.mark.parametrize(("blocked_by", "visible"), [("100", True), ("999", False)])
def test_emergency_waiter_sql_matches_the_same_stable_edge(tmp_path, blocked_by, visible):
    from common.evidence.lock_scope import lock_sample_material

    pair = {**_pair("101", "21", "100", "20"), "waiter_query": "<insufficient privilege>", "waiter_wait_s": None}
    rows = _rows([pair])
    sample = dict(sessionid="101", block_sessionid=blocked_by, state="active", query_sample="update app.b set v=1",
                  query_sec=0, client_connection=1)
    rows["emergency.snapshot_capture"] = [sample]
    item = next(r for r in _collect(tmp_path, rows).items if r.metric == "root_waiters")
    material = "\n".join(lock_sample_material(item))
    assert (sample["query_sample"] in material) == visible
    assert ("没采到等待方语句" in material) != visible
    assert ("等待方语句最长已运行 0.0s" in item.summary) == visible
    assert "持锁方已空闲" not in item.summary + material and "基本都在等锁" not in material


def test_legacy_ledger_never_claims_both_queries_or_idle_age():
    from common.evidence.lock_scope import lock_sample_material

    row = ledger.EvidenceItem.from_dict(dict(id="E2", source="triage.lock_chain", metric="root_waiters",
                                            summary="根会话 7(app, state=idle in transaction，事务已持续 90s)，持锁方语句 update app.t set x=2"))
    material = "\n".join(lock_sample_material(row))
    assert "没采到等待方语句" in material and "双方语句" not in material
    assert "持锁方已空闲" not in material and "基本都在等锁" not in material and "锁类型" not in material


def test_root_lock_claim_accepts_its_own_direct_grant_only(tmp_path):
    from common.evidence.lock_scope import supports_row_lock_claim, supports_table_lock_claim

    direct = {**_pair("101", "21", "100", "20"), "locktype": "relation", "lock_object": "app.outer_table",
              "locktag": "3:4:0:0:0:0"}
    nested = {**_pair("102", "22", "101", "21"), "locktype": "tuple", "lock_object": "app.inner_table",
              "locktag": "3:9:0:2a:0:5"}
    item = next(r for r in _collect(tmp_path, _rows([direct, nested])).items if r.metric == "root_waiters")
    assert supports_table_lock_claim("持有 app.outer_table 表级锁", [item])
    assert not supports_row_lock_claim("持有 app.inner_table 行锁", [item])
    item = next(r for r in _collect(tmp_path, _rows([nested])).items if r.metric == "root_waiters")
    assert supports_row_lock_claim("持有 app.inner_table 行锁", [item])
    assert not supports_row_lock_claim("持有 app.inner_table(id=42) 行锁", [item])


def test_compact_triage_shows_live_waiter_query_and_preserves_a_submittable_template(tmp_path):
    import json
    from common.triage.summary import render_triage_stdout

    class Runner:
        def run(self, name, values):
            return rows.get(name, [])

    pair = {**_pair("101", "21", "100", "20"), "waiter_query": "update app.orders set state=9 where id=42",
            "locktag": "3:4:0:0:0:6"}
    rows = _rows([pair])
    pack = collect_triage(Runner(), query_text="请定位当前更新为何阻塞", kb_dir=tmp_path/"absent", detail_dir=tmp_path/"details")
    text = render_triage_stdout(pack, "/tmp/ledger.json")
    assert pair["waiter_query"] in text and "锁记录 transactionid" in text
    assert len(text.encode()) <= 2048 and "detail" in text
    assert json.loads(text.splitlines()[-2])["root_causes"][0]["candidate_id"]


@pytest.mark.parametrize(("age", "holder_age", "status", "measured_wait", "approx"), [
    (23.9, 26.1, "acquire lock", None, True),
    (23.9, 1.0, "acquire lock", None, False),
    (23.9, 26.1, "wait io", None, False),
    (23.9, 26.1, "acquire lock", 3.7, False),
])
def test_approximate_wait_uses_the_same_edge_and_yields_to_a_direct_clock(
        tmp_path, age, holder_age, status, measured_wait, approx):
    from common.evidence.renderer import render_writing_views

    pair = {**_pair("101", "21", "100", "20"), "waiter_wait_s": age,
            "holder_xact_age_s": holder_age, "waiter_query": "update app.orders set price=5 where id=42"}
    source = _rows([pair])
    source["emergency.snapshot_capture"][0]["wait_status"] = status
    case = _collect(tmp_path, source)
    chain = next(i for i in case.items if i.metric == "root_waiters")
    ids = [chain.id]
    if measured_wait:
        clock = ledger.EvidenceItem("E99", "lockwait.details", "等待方会话 101 实际等锁时长 3.7 秒",
                                    category="lockwait", metric="wait_seconds", value=measured_wait, objects=("20", "101"))
        case = replace(case, items=(*case.items, clock))
        ids.append(clock.id)
    allowed = ["等待方被挡了约 24 秒", "更新被阻塞 23.9 秒"] if approx else []
    denied = ["等待方实际等锁时长 23.9 秒", "更新被阻塞约 25 秒"]
    if not approx:
        denied.append("等待方被挡了约 24 秒")
    if measured_wait:
        allowed.append("等锁 3.7 秒")
    from common.evidence.grounding import ungrounded_number
    for claim in allowed:
        assert not ungrounded_number(claim, [i for i in case.items if i.id in ids])
    for claim in (*allowed, *denied):
        submission = prepare_submission(case, {"root_causes": [{"candidate_id": chain.id, "evidence_ids": ids,
                                                                "evidence_points": [claim]}]})
        assert submission.result.ok, submission.result.violations
        _, (facts, writing) = render_writing_views(case, submission)
        assert ("这段时间基本都在等锁" in writing) == approx
        assert (claim in submission.judgment.root_causes[0].evidence_points) == (claim in allowed)
        assert ("实际等锁时长 3.7 秒" in facts) == bool(measured_wait)


@pytest.mark.parametrize(("waiter_sql", "same"), [
    ("update app.orders set status='new', changed=now() where id=42;", True),
    ("update app.orders set status='new' where id=43;", False),
    ("update app.archive set status='new' where id=42;", False),
    ("update app.orders set status='new' where id=42 or id=43;", False),
    ("update app.orders set status='where id=42';", False),
])
def test_row_conflict_inference_needs_two_matching_update_targets_on_the_transaction_edge(tmp_path, waiter_sql, same):
    from common.evidence.lock_scope import lock_sample_material

    pair = {**_pair("101", "21", "100", "20"), "holder_query": "UPDATE app.orders SET status='old' WHERE id = 42;",
            "waiter_query": waiter_sql}
    case = _collect(tmp_path, _rows([pair]))
    text = "\n".join(lock_sample_material(next(i for i in case.items if i.metric == "root_waiters")))
    assert ("app.orders 的 id = 42，结合这条等待边可推断为同一行更新冲突" in text) == same
    assert "锁类型 transactionid" in text and "锁记录中的表" not in text
