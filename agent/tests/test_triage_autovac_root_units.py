"""阻塞链根会话是自动清理(autovacuum worker)时的首诊与证据门(1.6.1-r2)。

机制:
  · 根会话是自动清理时不生成应用侧释放锁 / 核对事务边界的处置,也不采回滚风险;改出专用处置:止血是不取消、
    不断开清理、由被挡操作的发起方撤回,根治是 DBA 评估限速参数、低峰手工 VACUUM FREEZE、设冻结水位告警;
  · 首诊补采此刻在跑的自动清理和各库事务号年龄,记成台账证据挂到该锁候选上;取数失败记进跳过项;
  · 锁链证据摘要带上锁对象和双方锁模式;证据门核对机制里的锁模式时也认同一条记录的锁对数据;
  · 证据门只退回机制表述时,退回提示写明处置可原样保留;
  · 带前缀的语句号写法(sql_id N / sql_id=N / unique_sql_id N / 语句号 N)只要数字在所引记录里就不算陌生对象。
"""
import dataclasses
import io
import json
import sys

import pytest

from common import lockholder
from common.evidence import action_policy, grounding
from common.evidence.gate import MECHANISM_ONLY_HINT, GateViolation, mechanism_only_hint
from common.evidence.ledger import EvidenceItem, from_triage_pack, save_ledger
from common.evidence.public_answer import _lock_finding
from common.evidence.schema import ActionItem
from common.evidence.submission import prepare_submission
from common.triage import lock_dup, pack, summary, vacuum_root
from common.triage.candidates import action_candidates
from common.triage.knowledge import root_state
from common.triage.lock_chain import analyze_lock_chain, lock_evidence_fields
from test_wp5_memory_diagnose_cli_units import _load_diagnose_module  # noqa: E402

WRAP_SQL = "autovacuum: VACUUM s.t (to prevent wraparound)"
PLAIN_SQL = "autovacuum: VACUUM ANALYZE s.t"
DDL = "CREATE INDEX idx_a ON s.t (c)"
QUESTION = "给 s.t 建索引一直卡着，是被什么挡住了？"
FANOUT_QUESTION = "s.t 上线后更新阻塞，请查锁链和近期变更"
MECHANISM = "防回卷 autovacuum 持 ShareUpdateExclusiveLock，与 CREATE INDEX 的 ShareLock 互斥，建索引只能排队等清理做完"


class Runner:
    def __init__(self, rows, fail=()):
        self.rows, self.fail, self.calls = dict(rows), set(fail), []

    def run(self, name, values=None):
        self.calls.append(name)
        if name in self.fail:
            raise OSError("connection reset")
        return list(self.rows.get(name, ()))


def _rows(holder_app="AutoVacWorker", holder_query=WRAP_SQL, workers=True):
    pair = dict(holder_pid="7", holder_sessionid="7", holder_state="active", holder_query=holder_query,
                holder_app=holder_app, holder_mode="ShareUpdateExclusiveLock", waiter_mode="ShareLock",
                locktype="relation", lock_object="s.t", locktag="r:1", waiter_pid="8", waiter_sessionid="8",
                waiter_app="app-a", waiter_query=DDL, waiter_wait_s="120.0", holder_xact_age_s="900.0")
    sessions = [dict(sessionid="8", pid="8", state="active", block_sessionid="7", client_connection="1", app_name="app-a",
                     query_sample=DDL, query_sec="120.0", wait_status="acquire lock"),
                dict(sessionid="7", pid="7", state="active", block_sessionid="0", client_connection="0",
                     app_name=holder_app, query_sample=holder_query, query_sec="900.0", wait_status="none")]
    rows = {"lockwait.chain": [dict(sessionid="8", block_sessionid="7")], "lockwait.pairs": [pair],
            "emergency.snapshot_capture": sessions,
            "vacuum.freeze_age": [dict(datname="db_a", freeze_age="210", max_age="200", freeze_table_age="150"),
                                  dict(datname="db_b", freeze_age="10", max_age="200", freeze_table_age="150")]}
    if workers:
        rows["vacuum.autovac_workers"] = [dict(pid="7", sessionid="7", xact_age_s="900.0", query=holder_query),
                                          dict(pid="9", sessionid="9", xact_age_s="5.0", query="autovacuum: VACUUM s.u")]
    return rows


def _triage(tmp_path, question=QUESTION, fail=(), **kw):
    runner = Runner(_rows(**kw), fail=fail)
    result = pack.collect_triage(runner, query_text=question, kb_dir=tmp_path / "none", detail_dir=tmp_path)
    return runner, result


def _lock(result):
    lock, = [e for e in result.evidence if e.source == "triage.lock_chain"]
    return lock


# ---------------------------------------------------------------- 识别

@pytest.mark.parametrize("app, query, expected", [
    ("AutoVacWorker", WRAP_SQL, lockholder.WRAPAROUND),
    ("AutoVacWorker", PLAIN_SQL, lockholder.AUTOVACUUM),
    ("lock", WRAP_SQL, lockholder.WRAPAROUND),             # 应用名没取到,语句开头也认
    ("app-a", "UPDATE s.t SET v = 1", ""),
])
def test_cleanup_root_is_recognized_by_its_own_name_or_statement(app, query, expected):
    item = EvidenceItem(id="E1", source="triage.lock_chain", kind="measured", category="lock", metric="root_waiters",
                        value=1, objects=("7", app, "s.t"), summary="阻塞根会话 7(%s, state=active) 挡住 1 个等待会话，持锁方语句 %s"
                        % (app, query))
    assert vacuum_root.kind(item) == expected
    assert vacuum_root.root_kind({"app_name": app, "query": query}) == expected


def test_a_waiter_or_other_source_is_not_a_cleanup_root():
    item = EvidenceItem(id="E1", source="triage.lock_chain", kind="measured", category="lock", metric="lock_cycle",
                        objects=("deadlock",), summary="持锁方语句 " + WRAP_SQL)
    assert vacuum_root.kind(item) == ""


# ---------------------------------------------------------------- 首诊:不采回滚风险,补采清理状态

@pytest.mark.parametrize("question", [QUESTION, FANOUT_QUESTION])
def test_cleanup_root_skips_rollback_risk_and_samples_cleanup_state(tmp_path, question):
    runner, result = _triage(tmp_path, question)
    assert "diag.xact_rollback_risk" not in runner.calls
    assert {"vacuum.autovac_workers", "vacuum.freeze_age"} <= set(runner.calls)
    assert not any(e.source == "confirm.xact_rollback_risk" for e in result.evidence)
    workers, = [e for e in result.evidence if e.source == vacuum_root.WORKERS_SOURCE]
    freeze, = [e for e in result.evidence if e.source == vacuum_root.FREEZE_SOURCE]
    assert workers.objects == ("pid=7",) and workers.value == 2 and workers.ts
    assert workers.summary.index("pid=7（阻塞根会话）") < workers.summary.index("pid=9")
    assert freeze.objects == () and freeze.value == 210 and freeze.baseline == 200
    assert "db_a 210（阈值的 105.0%）" in freeze.summary and "已超过防回卷阈值" in freeze.summary
    cause, = result.candidate_causes
    assert cause["title"] == vacuum_root.title(lockholder.WRAPAROUND)
    assert {workers.id, freeze.id} <= set(cause["evidence_ids"])
    assert all(workers.id not in ids and freeze.id not in ids for ids in cause["confirm_check"].values())


def test_failed_cleanup_reads_degrade_into_skipped_items(tmp_path):
    runner, result = _triage(tmp_path, fail={"vacuum.autovac_workers"})
    assert any(s.startswith("vacuum.autovac_workers:单项降级") for s in result.skipped_items)
    assert not any(e.source == vacuum_root.WORKERS_SOURCE for e in result.evidence)
    freeze, = [e for e in result.evidence if e.source == vacuum_root.FREEZE_SOURCE]
    cause, = result.candidate_causes
    assert freeze.id in cause["evidence_ids"] and "diag.xact_rollback_risk" not in runner.calls


def test_root_not_among_running_workers_is_said_without_naming_it_as_object():
    fields = vacuum_root.workers_fields({"pid": "7", "sessionid": "7"}, [dict(pid="9", sessionid="9", query="autovacuum: VACUUM s.u")])
    assert fields["objects"] == () and "pid=7 不在其中" in fields["summary"]
    empty = vacuum_root.workers_fields({"pid": "7", "sessionid": "7"}, [])
    assert empty["value"] == 0 and "没有在跑的自动清理" in empty["summary"]
    assert vacuum_root.freeze_fields([dict(datname="db_a", freeze_age="x")]) is None


def test_ordinary_application_root_still_samples_rollback_risk(tmp_path):
    runner, result = _triage(tmp_path, FANOUT_QUESTION, holder_app="app-b", holder_query="UPDATE s.t SET v = 1")
    assert "vacuum.autovac_workers" not in runner.calls and "vacuum.freeze_age" not in runner.calls
    assert result.dispatch_plan.mode != "fanout" or "diag.xact_rollback_risk" in runner.calls
    codes = [c["candidate_id"] for c in action_candidates(result)]
    assert any(code.endswith("-APP") for code in codes) and not any("AUTOVAC" in code for code in codes)


# ---------------------------------------------------------------- 处置

def _choices(result):
    lock = _lock(result)
    return lock, [c for c in action_candidates(result) if c["cause_candidate_id"] == lock.id]


def test_cleanup_root_gets_hold_and_freeze_actions_not_application_ones(tmp_path):
    _, result = _triage(tmp_path)
    lock, choices = _choices(result)
    assert [c["candidate_id"] for c in choices] == ["A-%s-AUTOVAC" % lock.id, "A-%s-AUTOVAC-FREEZE" % lock.id]
    hold, freeze = (ActionItem.from_dict(c["action"]) for c in choices)
    for act in (hold, freeze):
        assert list(action_policy.field_errors(act)) == []
        assert "应用负责人" not in act.text and "事务边界" not in act.text and "回滚" not in act.risk_reason
    assert not any("conditional_fallbacks" in c for c in choices)
    # 锁链里直接等它的只有会话 8(r2 复核):目标对象是被挡的等待会话、由 DBA 取消它等锁的语句,worker 只在「不要断开或取消它」里
    assert (hold.priority, hold.role, hold.kind, hold.executor, hold.manual) == ("P0", "止血", "未知", "DBA", True)
    assert "不要断开或取消" in hold.text and "很快会重新发起" in hold.text and "发起方撤回" in hold.text
    assert "清理完成后再执行" in hold.text and hold.target == "会话 8"
    assert (freeze.priority, freeze.role, freeze.kind, freeze.executor) == ("P1", "根治", "清理死元组", "DBA")
    assert all(word in freeze.text for word in ("限速参数", "低峰", "VACUUM FREEZE", "告警")) and freeze.target == "s.t"


def test_plain_autovacuum_root_explains_it_usually_yields(tmp_path):
    _, result = _triage(tmp_path, holder_query=PLAIN_SQL)
    lock, choices = _choices(result)
    cause, = result.candidate_causes
    assert cause["title"] == vacuum_root.title(lockholder.AUTOVACUUM)
    hold = ActionItem.from_dict(choices[0]["action"])
    assert "数据库自己取消让路" in hold.text and "to prevent wraparound" not in hold.text
    assert list(action_policy.field_errors(hold)) == []


@pytest.mark.parametrize("actions", [["AUTOVAC"], ["AUTOVAC", "AUTOVAC-FREEZE"]])
def test_template_and_written_mechanism_pass_the_gate(tmp_path, actions):
    _, result = _triage(tmp_path)
    out = summary.render_triage_stdout(result, "/tmp/ledger.json")
    sample = json.loads(out.rstrip("\n").split("\n")[-2])
    ledger = from_triage_pack(result, query_text=QUESTION)
    assert prepare_submission(ledger, sample).result.ok
    lock = _lock(result)
    written = {"status": "confirmed", "root_causes": [{"candidate_id": lock.id, "db_mechanism": MECHANISM}],
               "actions": [{"root_cause_id": "RC1", "candidate_id": "A-%s-%s" % (lock.id, code)} for code in actions]}
    checked = prepare_submission(ledger, written)
    assert checked.result.ok, checked.result.violations
    chosen = [a.candidate_id for a in checked.judgment.actions]
    assert {"A-%s-%s" % (lock.id, code) for code in actions} <= set(chosen)
    assert all(code.startswith("A-%s-AUTOVAC" % lock.id) for code in chosen)   # 只补本候选的根治项,不混入应用侧处置


# ---------------------------------------------------------------- 锁链证据带锁模式

def _root(pairs):
    return {"sessionid": "7", "pid": "7", "app_name": "app-b", "state": "active", "query": "UPDATE s.t SET v = 1",
            "xact_age_s": 30.0, "idle_age_s": None, "max_wait_s": 12.0, "waiter_apps": ["app-a"],
            "lock_object": "s.t", "waiter_statements": (), "waiter_pairs": tuple(pairs), "waiters": 1}


def test_lock_chain_summary_names_lock_object_and_both_modes():
    pairs = [dict(holder_mode="RowExclusiveLock", waiter_mode="ShareLock", locktype="relation", lock_object="s.t"),
             dict(holder_mode="ExclusiveLock", waiter_mode="ShareLock", locktype="transactionid", lock_object="")]
    fields = lock_evidence_fields(_root(pairs))
    assert "锁对象 s.t，持有模式 RowExclusiveLock，等待方请求模式 ShareLock" in fields["summary"]
    assert "transactionid 锁，持有模式 ExclusiveLock，等待方请求模式 ShareLock" in fields["summary"]
    item = EvidenceItem(id="E1", source="triage.lock_chain", kind="measured", category="lock", metric="root_waiters",
                        value=1, objects=fields["objects"], summary=fields["summary"])
    assert lock_dup.holder_statement(item) == "UPDATE s.t SET v = 1" and root_state(item) == "active"
    assert _lock_finding(item).startswith("这次阻塞来自 app-b 的会话 pid=7")


def test_lock_chain_summary_from_measured_pairs():
    rows = _rows()
    locks = analyze_lock_chain(rows["lockwait.chain"], (), rows["lockwait.pairs"], rows["emergency.snapshot_capture"])
    summary_text = lock_evidence_fields(locks.root_sessions[0])["summary"]
    assert "持有模式 ShareUpdateExclusiveLock，等待方请求模式 ShareLock" in summary_text
    assert summary_text.endswith("，持锁方语句 " + WRAP_SQL)


def _chain_item(summary_text, pairs=(), samples=()):
    return EvidenceItem(id="E1", source="triage.lock_chain", kind="measured", category="lock", metric="root_waiters",
                        value=1, objects=("7", "app-b", "s.t"), summary=summary_text, waiter_pairs=tuple(pairs),
                        waiter_statements=tuple(samples))


def test_mechanism_lock_modes_are_checked_against_the_same_records_pairs():
    plain = "阻塞根会话 7(app-b, state=active) 挡住 1 个等待会话，持锁方语句 UPDATE s.t SET v = 1"
    pair = dict(holder_mode="ShareUpdateExclusiveLock", waiter_mode="ShareLock", holder_sessionid="7", waiter_sessionid="8")
    assert grounding._missing_mechanism(MECHANISM, [_chain_item(plain)]) == "ShareUpdateExclusiveLock"
    assert grounding._missing_mechanism(MECHANISM, [_chain_item(plain, [pair])]) == ""
    indirect = {"sessionid": "9", "holder_sessionid": "8", "locks": (dict(holder_mode="ShareUpdateExclusiveLock",
                                                                          waiter_mode="ShareLock"),)}
    assert grounding._missing_mechanism(MECHANISM, [_chain_item(plain, samples=[indirect])]) == ""
    assert grounding._missing_mechanism("持有 AccessExclusiveLock", [_chain_item(plain, [pair])]) == "AccessExclusiveLock"


# ---------------------------------------------------------------- 退回提示

def test_mechanism_only_return_says_actions_can_stay():
    mechanism = GateViolation("root_cause.db_mechanism", "gate2.causal_support", "实测证据没有支持该机制：X")
    assert mechanism_only_hint([mechanism]) == MECHANISM_ONLY_HINT and "处置未被退回，可原样保留，只改机制表述" in MECHANISM_ONLY_HINT
    assert mechanism_only_hint([GateViolation("root_causes[1].db_mechanism", "gate2.causal_support", "x")])
    action = GateViolation("actions[0].kind", "gate3.action_kind", "x")
    assert mechanism_only_hint([mechanism, action]) == "" and mechanism_only_hint([]) == ""


def test_render_retry_prompt_keeps_actions_when_only_mechanism_returned(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    _, result = _triage(tmp_path)
    ledger = from_triage_pack(result, query_text=QUESTION)
    lock = _lock(result)
    wrong = MECHANISM.replace("ShareUpdateExclusiveLock", "AccessExclusiveLock")
    judgment = {"status": "confirmed", "root_causes": [{"candidate_id": lock.id, "db_mechanism": wrong}],
                "actions": [{"root_cause_id": "RC1", "candidate_id": "A-%s-AUTOVAC" % lock.id}]}
    path = save_ledger(ledger)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(judgment, ensure_ascii=False)))
    assert _load_diagnose_module().main(["render", "--ledger", str(path), "--judgment=-"]) == 2
    err = capsys.readouterr().err
    assert "db_mechanism" in err and MECHANISM_ONLY_HINT in err


# ---------------------------------------------------------------- 带前缀的语句号

def _sql_row(summary_text, objects=("123",)):
    return EvidenceItem(id="E3", source="triage.sql_delta", kind="measured", category="sql_delta", metric="sql_calls_surge",
                        value=5, objects=objects, summary=summary_text)


@pytest.mark.parametrize("name", ["sql_id 123", "sql_id=123", "unique_sql_id 123", "unique_sql_id=123", "语句号 123"])
@pytest.mark.parametrize("summary_text", ["SQL 123 调用次数上涨", "语句号 123 调用次数上涨", "调用次数上涨"])
def test_prefixed_statement_id_is_found_in_objects_or_text(name, summary_text):
    facts = grounding.item_text(_sql_row(summary_text))
    assert grounding.names_object(name, facts)
    assert grounding.supports_action_target(name, [_sql_row(summary_text)])
    assert grounding._named_facts("请核对 %s 的调用来源" % name, [_sql_row(summary_text)]) == ""


@pytest.mark.parametrize("name", ["sql_id 999", "unique_sql_id 999", "语句号 999", "sql_id 10"])
def test_prefixed_statement_id_absent_from_records_is_still_flagged(name):
    row = dataclasses.replace(_sql_row("10:00:00 至 10:05:00 调用 12.5 次"), ts="2026-01-01 10:00:00")
    assert not grounding.names_object(name, grounding.item_text(row))
    assert not grounding.supports_action_target(name, [row])
