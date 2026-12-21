"""锁链根会话的直接等待方是排队中的排他 DDL:先由 DBA 取消(或发起方撤回)这条 DDL(1.6.1-r2)。

DDL 还没拿到锁、没改动任何数据,后面的读写都排在它后面;先取消它就能放行后面的请求,再处理根会话。原先处置全围着
根会话转(提交 / 回滚、DBA 结束后备),「先撤回排队中的 DDL」只在锁等待技能的输出里提一句。钉住:
  1. 判定(evidence/lock_scope.queued_ddl_waiter)全按锁链实测:直接等根会话的只有一个会话、请求排他锁、采到的语句是改结构的 DDL,
     后面还有会话排队(显式锁表、清表、整表重写、语句没采到都不算);
  2. 首诊给出 P0 止血候选 A-<id>-DDL(执行人 DBA、类别未知、目标是 DDL 会话、措辞与自动清理那条共用 NO_SIDE_EFFECT);
     自动清理根会话走它自己的处置、同一过程重复拉起的不给;
  3. 默认模板把它排在根会话的止血前面,原样提交过证据门,写作素材里依次是:取消 DDL、根会话止血、DBA 结束后备;
  4. 证据门只为这种等待边放行「取消 / 撤回」:等锁的普通读写、带别的操作的写法照旧退回。
"""
import json
from dataclasses import replace

import pytest

from common.evidence import EvidenceItem, EvidenceLedger, prepare_submission, render_writing_brief
from common.evidence.lock_scope import EXCLUSIVE_DDL_MODE, queued_ddl_waiter, waiter_review_rows
from common.evidence.public_answer import render_public_answer
from common.triage import pack, summary
from common.triage.candidates import action_candidates
from common.triage.knowledge import queued_ddl_action
from common.triage.vacuum_root import NO_SIDE_EFFECT

DDL = "ALTER TABLE s.t ADD COLUMN c2 int"
DML = "UPDATE s.t SET v = 2 WHERE id = $1"


def _pair(mode=EXCLUSIVE_DDL_MODE, waiter="8", holder="7", app="ops-a"):
    return {"holder_sessionid": holder, "holder_pid": holder, "waiter_sessionid": waiter, "waiter_pid": waiter,
            "waiter_mode": mode, "holder_mode": "AccessShareLock", "waiter_app": app, "locktype": "relation",
            "lock_object": "s.t"}


def _item(state="idle in transaction", app="app-b", value=3, pairs=None, behind=True, statement="SELECT 1 FROM s.t",
          waiter_query=DDL):
    samples = [{"sessionid": "8", "holder_sessionid": "7", "app": "ops-a", "query": waiter_query}] if waiter_query else []
    if behind:
        samples += [{"sessionid": str(n), "holder_sessionid": "8", "app": "app-a", "query": DML} for n in (9, 10)]
    summary_text = (f"阻塞根会话 7({app}, state={state}，事务已持续 900.0s，锁对象 s.t，持有模式 AccessShareLock，"
                    f"等待方请求模式 AccessExclusiveLock) 挡住 {value} 个等待会话，等待方 ops-a、app-a，持锁方语句 {statement}")
    return EvidenceItem("E1", "triage.lock_chain", summary_text, metric="root_waiters", value=value,
                        objects=("7", app, "s.t"), waiter_pairs=tuple(pairs if pairs is not None else [_pair()]),
                        waiter_statements=tuple(samples))


def _ledger(item):
    return EvidenceLedger("L", "demo", "demo｜openGauss 5.0.3，主库", items=(item,), query_text="改表卡住，要不要杀掉它？")


# ---------------------------------------------------------------- 判定
def test_queued_exclusive_ddl_is_recognised_from_the_lock_chain_measurements():
    assert queued_ddl_waiter(_item())["waiter_sessionid"] == "8"
    assert queued_ddl_waiter(_item(value=1, behind=True))                     # 等待方语句里有人在等它
    assert queued_ddl_waiter(_item(value=3, behind=False))                    # 等待会话数多于 1
    assert queued_ddl_waiter(_item(waiter_query="  drop index s.t_i1"))       # 大小写、前导空白不影响


@pytest.mark.parametrize("kw", [
    dict(pairs=[_pair(mode="ShareLock")]),                                    # 等锁的普通读写 / 建索引
    dict(pairs=[_pair(mode="RowExclusiveLock")]),
    dict(pairs=[_pair(), _pair(waiter="11", mode="RowExclusiveLock")]),       # 直接等根会话的不止一个
    dict(pairs=[]),
    dict(value=1, behind=False),                                              # 后面没人排队
    dict(pairs=[_pair(holder="99")]),                                         # 等待边不指向这个根会话
    dict(waiter_query="LOCK TABLE s.t IN ACCESS EXCLUSIVE MODE"),             # 显式锁表不是 DDL
    dict(waiter_query="TRUNCATE s.t"),                                        # 清表 / 整表重写不按「改到低峰重做」处理
    dict(waiter_query="VACUUM FULL s.t"),
    dict(waiter_query=""),                                                    # 等待方语句没采到
])
def test_other_waiters_are_not_a_queued_ddl(kw):
    assert queued_ddl_waiter(_item(**kw)) == {}
    assert queued_ddl_action(_item(**kw)) is None


# ---------------------------------------------------------------- 候选
@pytest.mark.parametrize("state", ["idle in transaction", "active"])
def test_cancel_the_queued_ddl_is_a_p0_dba_candidate(state):
    choices = action_candidates(_ledger(_item(state=state)))
    ddl, = [c for c in choices if c.get("queued_ddl")]
    act = ddl["action"]
    assert ddl["candidate_id"] == "A-E1-DDL" and ddl["cause_candidate_id"] == "E1"
    assert (act["priority"], act["role"], act["executor"], act["kind"], act["target"]) == ("P0", "止血", "DBA", "未知", "会话 8")
    assert "由 DBA 取消（或由发起方撤回）这条排队中的 DDL" in act["text"] and NO_SIDE_EFFECT in act["text"]
    assert "低峰" in act["text"] and "ops-a 发起的会话 8" in act["text"] and "pid=7" in act["text"]
    assert act["approval"] == "需要且待审批" and act["manual"]
    assert any(c["candidate_id"] == "A-E1-APP" and c["action"]["role"] == "止血" for c in choices)   # 根会话的止血照旧


@pytest.mark.parametrize("kw", [
    dict(app="AutoVacWorker", statement="autovacuum: VACUUM s.t", state="active"),   # 自动清理走 vacuum_root 自己的处置
    dict(statement=DDL),                                                               # 同一语句两份互等
])
def test_cleanup_root_or_duplicate_statement_gets_no_extra_candidate(kw):
    item = _item(**kw)
    if "AutoVac" not in kw.get("app", ""):
        item = replace(item, waiter_statements=({"sessionid": "8", "holder_sessionid": "7", "query": DDL},))
    assert not any(c.get("queued_ddl") for c in action_candidates(_ledger(item)))


# ---------------------------------------------------------------- 提交与证据门
def _submit(ledger, ids):
    return prepare_submission(ledger, {"status": "confirmed", "root_causes": [{"candidate_id": "E1"}],
                                       "actions": [{"root_cause_id": "RC1", "candidate_id": i} for i in ids]})


def test_both_relief_candidates_pass_the_gate_in_order():
    ledger = _ledger(_item())
    result = _submit(ledger, ["A-E1-DDL", "A-E1-APP"])
    assert result.result.ok, result.result.violations
    facts = render_writing_brief(ledger, result).split("### 正文禁提")[0]
    order = [facts.index(s) for s in ("由 DBA 取消（或由发起方撤回）", "核对持锁会话 pid=7", "P0 止血没奏效时的下一步")]
    assert order == sorted(order)
    answer = render_public_answer(result)
    assert answer.index("这条排队中的 DDL") < answer.index("核对持锁会话 pid=7")


def _waiter_check(item, **changes):
    """证据门对「目标是等待方会话」的处置的核对(lock_scope.waiter_review_rows):返回退回理由,放行时为空串。"""
    ledger = _ledger(item)
    root = _submit(ledger, ["A-E1-APP"]).judgment.confirmed_root_causes()[0]
    act = replace(queued_ddl_action(_item()), root_cause_id=root.id, **changes)
    return waiter_review_rows(act, root, list(ledger.items), ledger)[1]


def test_gate_lets_only_the_queued_ddl_cancel_through():
    assert _waiter_check(_item()) == ""
    assert "只读复查" in _waiter_check(_item(pairs=[_pair(mode="RowExclusiveLock", app="app-a")]))   # 等锁的普通读写
    assert "只读复查" in _waiter_check(_item(pairs=[_pair(mode="ShareLock", app="app-a")]))
    assert _waiter_check(_item(), text=queued_ddl_action(_item()).text + "再由 DBA 结束该会话。")       # 带别的操作
    assert _waiter_check(_item(), text="由 DBA 核对会话 8 的来历后处理。")                               # 没写取消或撤回
    assert _waiter_check(_item(), kind="结束会话")


# ---------------------------------------------------------------- 默认模板
class _Runner:
    def __init__(self, rows):
        self.rows = rows

    def run(self, name, values=None):
        return list(self.rows.get(name, ()))


def _rows(mode):
    holder = "SELECT count(*) FROM s.t"
    pair = dict(holder_pid="7", holder_sessionid="7", holder_state="idle in transaction", holder_query=holder,
                holder_app="app-b", holder_mode="AccessShareLock", waiter_mode=mode, locktype="relation",
                lock_object="s.t", locktag="r:1", waiter_pid="8", waiter_sessionid="8", waiter_app="ops-a",
                waiter_query=DDL, waiter_wait_s="300.0", holder_xact_age_s="900.0")
    sessions = [dict(sessionid="7", pid="7", state="idle in transaction", block_sessionid="0", client_connection="0",
                     app_name="app-b", query_sample=holder, query_sec="900.0", wait_status="none"),
                dict(sessionid="8", pid="8", state="active", block_sessionid="7", client_connection="1",
                     app_name="ops-a", query_sample=DDL, query_sec="300.0", wait_status="acquire lock")]
    sessions += [dict(sessionid=str(n), pid=str(n), state="active", block_sessionid="8", client_connection="1",
                      app_name="app-a", query_sample=DML, query_sec="200.0", wait_status="acquire lock") for n in (9, 10)]
    chain = [dict(sessionid="8", block_sessionid="7"), dict(sessionid="9", block_sessionid="8"),
             dict(sessionid="10", block_sessionid="8")]
    return {"lockwait.chain": chain, "lockwait.pairs": [pair], "emergency.snapshot_capture": sessions}


@pytest.mark.parametrize("mode, queued", [(EXCLUSIVE_DDL_MODE, True), ("ShareLock", False)])
def test_default_template_puts_the_ddl_cancel_first_and_submits(tmp_path, mode, queued):
    question = "改表卡住，后面的更新都在等，要不要杀掉它？"
    result = pack.collect_triage(_Runner(_rows(mode)), query_text=question, kb_dir=tmp_path / "none", detail_dir=tmp_path)
    template = json.loads(json.dumps(summary.build_judgment_template(result), ensure_ascii=False))
    ids = [a["candidate_id"] for a in template["actions"]]
    lock_id = next(e.id for e in result.evidence if e.source == "triage.lock_chain")
    assert (ids[:2] == ["A-%s-DDL" % lock_id, "A-%s-APP" % lock_id]) is queued
    assert ids.count("A-%s-DDL" % lock_id) == (1 if queued else 0)
    from common.evidence.ledger import from_triage_pack
    submitted = prepare_submission(from_triage_pack(result, query_text=question), template)
    assert submitted.result.ok, submitted.result.violations
