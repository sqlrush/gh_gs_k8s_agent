"""阻塞链根会话是自动清理时,止血的目标对象、限速读数与根治补充(1.6.1-r2 复核)。

缘由(评测复核):止血的目标对象原来是清理 worker 的 pid、执行人是应用侧,正文却写「由 DBA 取消被挡住的 DDL」,
读的人会拼成「由 DBA 取消 worker」—— 正好是不能做的事。现在:
  · 锁链里直接等它的只有一个会话时,目标对象是那个被挡的等待会话、执行人 DBA;worker 的 pid 只留在
    「不要断开或取消它」那句里;直接等它的不止一个或取不到时保持原写法;
  · 证据门只为自动清理根会话放行这一种对等待会话的处置(取消它等锁的语句 / 发起方撤回),结束会话等照旧退回;
  · 首诊补采自动清理的限速参数,限速间隔实际为 0 时写明不限速,挂进该候选的证据组;
  · 根治补上大表 DDL 前先查自动清理和冻结水位、DDL 会话带上较短的锁等待上限(只对该会话),不混进别的处置类别。
会话号、表名、应用名都是虚构的,不连库。
"""
import dataclasses
import json
import re

from common import guc_policy
from common.evidence import action_policy, lock_scope
from common.evidence.ledger import EvidenceItem, from_triage_pack
from common.evidence.schema import ActionItem
from common.evidence.submission import prepare_submission
from common.triage import pack, summary, vacuum_root
from test_triage_autovac_root_units import DDL, QUESTION, WRAP_SQL, Runner, _choices, _lock, _rows

COST_ROWS = [dict(name="autovacuum_vacuum_cost_delay", setting="0"), dict(name="autovacuum_vacuum_cost_limit", setting="-1"),
             dict(name="vacuum_cost_delay", setting="0"), dict(name="vacuum_cost_limit", setting="200")]


def _triage(tmp_path, rows):
    return pack.collect_triage(Runner(rows), query_text=QUESTION, kb_dir=tmp_path / "none", detail_dir=tmp_path)


def _hold(result):
    _, choices = _choices(result)
    return ActionItem.from_dict(choices[0]["action"]), [ActionItem.from_dict(c["action"]) for c in choices[1:]]


def _submit_template(result):
    out = summary.render_triage_stdout(result, "/tmp/ledger.json")
    return prepare_submission(from_triage_pack(result, query_text=QUESTION), json.loads(out.rstrip("\n").split("\n")[-2]))


def _sentence(text, word):
    return next(s for s in re.split(r"[。；]", text) if word in s)


def test_hold_targets_the_blocked_waiter_and_keeps_the_worker_only_in_the_do_not_cancel_sentence(tmp_path):
    hold, _ = _hold(_triage(tmp_path, _rows()))
    assert (hold.target, hold.executor, hold.owner, hold.kind) == ("会话 8", "DBA", "dba", "未知")
    assert "pid=7" not in _sentence(hold.text, "由 DBA 取消")
    assert "不要断开或取消它" in _sentence(hold.text, "pid=7")
    assert hold.text.index("会话 8") < hold.text.index("由 DBA 取消") < hold.text.index("pid=7")
    assert list(action_policy.field_errors(hold)) == [] and not action_policy.advice_operations(hold)


def test_copied_template_passes_the_gate_with_the_waiter_as_target(tmp_path):
    checked = _submit_template(_triage(tmp_path, _rows()))
    assert checked.result.ok, checked.result.violations
    hold = next(a for a in checked.judgment.actions if a.priority == "P0")
    assert (hold.target, hold.executor) == ("会话 8", "DBA")


def test_more_than_one_direct_waiter_keeps_the_original_wording(tmp_path):
    rows = _rows()
    second = dict(rows["lockwait.pairs"][0], waiter_pid="10", waiter_sessionid="10", waiter_app="app-c")
    rows = dict(rows, **{"lockwait.pairs": [*rows["lockwait.pairs"], second],
                         "lockwait.chain": [*rows["lockwait.chain"], dict(sessionid="10", block_sessionid="7")],
                         "emergency.snapshot_capture": [*rows["emergency.snapshot_capture"],
                                                        dict(rows["emergency.snapshot_capture"][0], sessionid="10", pid="10",
                                                             app_name="app-c")]})
    result = _triage(tmp_path, rows)
    hold, _ = _hold(result)
    assert (hold.target, hold.kind, hold.executor) == ("pid=7", "应用侧处理", "应用侧")
    assert _submit_template(result).result.ok


def _lock_item(app="AutoVacWorker", query=WRAP_SQL):
    pair = dict(holder_sessionid="7", holder_pid="7", waiter_sessionid="8", waiter_pid="8", waiter_app="app-a",
                locktype="relation", lock_object="s.t", holder_mode="ShareUpdateExclusiveLock", waiter_mode="ShareLock")
    return EvidenceItem(id="E1", source="triage.lock_chain", kind="measured", category="lock", metric="root_waiters", value=1,
                        objects=("7", app, "s.t"), summary="阻塞根会话 7(%s, state=active) 挡住 1 个等待会话，持锁方语句 %s"
                        % (app, query), waiter_pairs=(pair,))


def _cancel(text, kind="未知"):
    return ActionItem(priority="P0", owner="dba", kind=kind, executor="DBA", approval="需要且待审批", text=text, target="会话 8")


def test_gate_only_lets_a_cancel_or_withdraw_through_for_a_cleanup_root():
    lock = _lock_item()
    edge = lock.waiter_pairs
    ok = _cancel("会话 8 还没拿到锁，由 DBA 取消它正在等锁的语句，或由发起方撤回。")
    assert lock_scope._withdraw_blocked(ok, [lock], edge)
    assert not lock_scope._withdraw_blocked(_cancel("由 DBA 人工断开会话 8。", kind="结束会话"), [lock], edge)
    assert not lock_scope._withdraw_blocked(_cancel("复查会话 8 是否仍在等锁。"), [lock], edge)        # 没有取消或撤回
    ordinary = _lock_item(app="app-b", query="UPDATE s.t SET v = 1")
    assert not lock_scope._withdraw_blocked(ok, [ordinary], edge)                                   # 普通应用根会话照旧
    indirect = (dict(edge[0], holder_sessionid="9", holder_pid="9"),)
    assert not lock_scope._withdraw_blocked(ok, [lock], indirect)                                   # 等待边不指向该根


def test_cost_reading_joins_the_cleanup_cause_and_passes_the_gate(tmp_path):
    result = _triage(tmp_path, dict(_rows(), **{vacuum_root.SETTINGS_SOURCE: COST_ROWS}))
    cost, = [e for e in result.evidence if e.source == vacuum_root.SETTINGS_SOURCE]
    assert cost.value == 0 and cost.metric == "autovac_cost_delay_ms"
    assert "autovacuum_vacuum_cost_delay = 0" in cost.summary and "沿用 vacuum_cost_limit = 200" in cost.summary
    assert "不限速" in cost.summary
    cause, = result.candidate_causes
    assert cost.id in cause["evidence_ids"] and all(cost.id not in ids for ids in cause["confirm_check"].values())
    assert _submit_template(result).result.ok


def test_cost_fields_follow_the_effective_delay():
    paced = vacuum_root.cost_fields([dict(name="autovacuum_vacuum_cost_delay", setting="20")])
    assert paced["value"] == 20 and "停 20 毫秒" in paced["summary"] and "不限速" not in paced["summary"]
    inherited = vacuum_root.cost_fields([dict(name="autovacuum_vacuum_cost_delay", setting="-1"),
                                         dict(name="vacuum_cost_delay", setting="0")])
    assert inherited["value"] == 0 and "沿用 vacuum_cost_delay = 0" in inherited["summary"] and "不限速" in inherited["summary"]
    assert vacuum_root.cost_fields([dict(name="autovacuum_naptime", setting="60")]) is None
    assert vacuum_root.cost_fields([]) is None


def test_failed_cost_read_degrades_into_skipped_items(tmp_path):
    runner = Runner(_rows(), fail={vacuum_root.SETTINGS_SOURCE})
    result = pack.collect_triage(runner, query_text=QUESTION, kb_dir=tmp_path / "none", detail_dir=tmp_path)
    assert any(s.startswith(vacuum_root.SETTINGS_SOURCE + ":单项降级") for s in result.skipped_items)
    assert not any(e.source == vacuum_root.SETTINGS_SOURCE for e in result.evidence)


def test_freeze_adds_the_ddl_guard_without_mixing_in_another_action_kind(tmp_path):
    _, rest = _hold(_triage(tmp_path, _rows()))
    freeze, = rest
    assert "大表做 DDL 或手工维护前" in freeze.text and "冻结水位" in freeze.text and "自动清理（autovacuum）" in freeze.text
    assert "执行 DDL 的会话带上较短的锁等待上限（lockwait_timeout，只对该会话）" in freeze.text
    assert action_policy.text_operations(freeze.text) == {"清理死元组"}
    assert list(action_policy.field_errors(freeze)) == [] and guc_policy.violations(freeze.text) == []
    assert "报错退出" in freeze.verify and "重试" in freeze.risk_reason


def test_hold_text_without_a_waiter_is_unchanged():
    assert vacuum_root.direct_waiter(dataclasses.replace(_lock_item(), waiter_pairs=())) == ("", "")
    assert vacuum_root.direct_waiter(_lock_item()) == ("8", "app-a")
    assert DDL.startswith("CREATE INDEX")
