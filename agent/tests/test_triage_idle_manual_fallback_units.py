"""事务内空闲的根会话:止血之外内置一条「由 DBA 人工结束该会话」的条件后备(knowledge.manual_fallback,1.6.1-r2)。

首诊对「事务内空闲、持锁挡住一批会话的根会话」只给「负责人核对后提交或回滚」;「由 DBA 结束该会话」只在知识库
有条目时才作为后备出现,负责人联系不上时没有下一步。钉住:
  1. 事务内空闲的根会话:止血候选带内置后备(措辞、执行人 DBA、目标会话、须另批),不生成「结束会话」处置;
  2. 提交后写作素材「建议要素」和交付正文都交代这条后备,需人工执行;
  3. 正在执行的会话、自动清理、同一过程重复拉起、停在提交上的会话一律不给;
  4. 知识库条文禁止断开会话、本次已采用知识库给的后备、判断里已有结束该会话的处置时不给;
  5. 首诊摘要在止血处置后面点一句(摘要限 2 KB,不展开)。
"""
from dataclasses import replace

import pytest

from common.evidence import EvidenceItem, EvidenceLedger, StructuredJudgment, prepare_submission, render_writing_brief
from common.evidence.public_answer import render_public_answer
from common.triage import pack, summary
from common.triage.candidates import action_candidates
from common.triage.knowledge import MANUAL_HINT, manual_fallback, manual_fallbacks, manual_split, manual_text

SENTENCE = ("联系不上负责人，或确认这笔事务可以回滚时，由 DBA 人工结束该会话"
            "（未提交的改动会回滚，作业要重跑并核对重复入账）")   # v1.7.2 rc9 补作业重跑
CASE = {"id": "S2-20240109", "title": "空闲事务持锁阻塞更新", "conclusion": "已确认", "score": 0.85,
        "versions": ["5.0.*", "7.0.*"], "anti_patterns": ["禁止首选直接断开数据库会话"],
        "action_conditions": ["先经应用侧释放连接池或回滚异常事务，仅应用无响应时由 DBA 人工断开"]}


def _ledger(state="idle in transaction", app="batch", statement="", kb=None, samples=()):
    tail = "，持锁方语句 " + statement if statement else ""
    row = EvidenceItem("E1", "triage.lock_chain",
                       f"阻塞根会话 731({app}, state={state}，事务已持续 30.0s) 挡住 40 个等待会话{tail}",
                       metric="root_waiters", value=40, objects=("731", app), waiter_statements=tuple(samples))
    return EvidenceLedger("L", "demo", "demo｜openGauss 5.0.3，主库", items=(row,), query_text="更新卡住",
                          kb_hits=kb or {})


def _relief(ledger):
    return next(row for row in action_candidates(ledger) if row["action"]["role"] == "止血")


def _submit(ledger, kb_adoption=None):
    return prepare_submission(ledger, {"status": "confirmed", "root_causes": [{"candidate_id": "E1"}],
                              "actions": [{"root_cause_id": "RC1", "candidate_id": _relief(ledger)["candidate_id"]}],
                              "kb_adoption": kb_adoption or {"precedent_matched": False}})


def test_idle_root_relief_carries_the_builtin_fallback_without_an_end_session_action():
    ledger = _ledger()
    relief = _relief(ledger)
    option = relief["manual_fallback"]
    assert manual_text(option) == SENTENCE
    assert option["executor"] == "DBA" and option["target"] == "pid=731" and option["priority"] == "P0"
    assert "审批" in option["approval"] and not relief.get("conditional_fallbacks")
    assert all(row["action"]["kind"] != "结束会话" for row in action_candidates(ledger))
    assert sum(1 for row in action_candidates(ledger) if row.get("manual_fallback")) == 1


def test_submission_brief_and_public_answer_explain_the_fallback():
    ledger = _ledger()
    result = _submit(ledger)
    assert result.result.ok, result.result.violations
    assert all(a.kind != "结束会话" for a in result.judgment.actions)
    option, = manual_fallbacks(result.judgment, ledger)
    assert option["cause"] and option["evidence_id"] == "E1"
    facts = render_writing_brief(ledger, result).split("### 正文禁提")[0]
    block = facts.split("P0 止血没奏效时的下一步", 1)[1]
    assert block.startswith("（") and "动作要点=" + SENTENCE in block
    assert all(part in block for part in ("目标对象=pid=731", "前置要求=须取得针对此会话的审批",
                                          "实施方式=由 DBA 经审批后人工执行", "所据记录=E1"))
    assert "执行人=" not in block.split("\n- ", 1)[0], "执行方并进「实施方式=」那句(v1.7.3 rc8,与已通过的处置同一写法)"
    assert "- P1 根治" not in facts.split("- P0 止血\n", 1)[1].split("P0 止血没奏效时的下一步", 1)[0]   # 紧跟同一会话的止血
    answer = render_public_answer(result)
    assert SENTENCE + "，需人工执行" in answer and "pid=731" in answer.split("的后备", 1)[1]
    assert answer.index("**止血（P0）**") < answer.index("**止血（P0）的后备**") < answer.index("**根治（P1）**")


def test_fallback_follows_only_the_relief_of_the_same_root_session():
    ledger = _ledger()
    result = _submit(ledger)
    options = manual_fallbacks(result.judgment, ledger)
    relief = next(a for a in result.judgment.actions if a.role == "止血")
    cure = next(a for a in result.judgment.actions if a.role == "根治")
    assert manual_split(relief, options) == (options, [])
    assert manual_split(cure, options) == ([], options)                     # 根治后面不接,留到全部处置之后
    assert manual_split(relief, options, ("E9",)) == ([], options)          # 别的根会话的止血也不接


@pytest.mark.parametrize("kw", [
    dict(state="active"),
    dict(app="AutoVacWorker", statement="autovacuum: VACUUM s.t"),
    dict(statement="COMMIT"),
    dict(statement="CALL s.p(1)", samples=[{"query": "call s.p(1);", "holder_sessionid": "731"}]),
])
def test_running_autovacuum_duplicate_or_commit_roots_get_no_fallback(kw):
    ledger = _ledger(**kw)
    assert not any(row.get("manual_fallback") for row in action_candidates(ledger))
    assert manual_fallback(ledger.items[0], []) is None


def test_commit_wait_cohort_is_not_a_lock_root():
    row = EvidenceItem("E1", "triage.commit_wait", "30 个会话停在提交上等同步备确认", metric="sync_commit_waiters",
                       value=30, objects=("同步提交",))
    assert manual_fallback(row, []) is None


def test_kb_ban_or_adopted_kb_fallback_suppresses_the_builtin():
    banned = _ledger(kb={"precedents": [{**CASE, "anti_patterns": ["一律禁止断开数据库会话"]}]})
    assert not any(row.get("manual_fallback") or row.get("conditional_fallbacks") for row in action_candidates(banned))
    ledger = _ledger(kb={"precedents": [CASE]})
    relief = _relief(ledger)
    assert relief.get("conditional_fallbacks") and not relief.get("manual_fallback")
    adopted = _submit(ledger, {"precedent_matched": True, "precedent_id": CASE["id"]})
    assert adopted.result.ok, adopted.result.violations
    assert manual_fallbacks(adopted.judgment, ledger) == []
    assert "P0 止血没奏效时的下一步" not in render_writing_brief(ledger, adopted)


def test_kb_rule_fallback_taken_through_its_action_replaces_the_builtin():
    rule = {"id": "GS-XACT-009", "severity": "建议", "rule": "空闲事务引发锁阻塞时优先由应用侧回收连接池。",
            "action_conditions": ["只有应用侧回收失败时，经审批由 DBA 人工结束会话"]}
    ledger = _ledger(kb={"rules": [rule]})
    assert _relief(ledger).get("conditional_fallbacks") and not _relief(ledger).get("manual_fallback")
    result = _submit(ledger)
    assert result.result.ok, result.result.violations
    assert manual_fallbacks(result.judgment, ledger) == []
    facts = render_writing_brief(ledger, result).split("### 正文禁提")[0]
    assert facts.count("没奏效时的升级做法") == 1 and "应用侧回收失败" in facts


def test_existing_end_session_action_or_unconfirmed_judgment_gets_no_builtin():
    ledger = _ledger()
    root = {"id": "RC1", "evidence_ids": ["E1"], "confirm_check": {"chain_closed_ids": ["E1"]}}
    app = dict(kind="应用侧处理", executor="应用侧", target="pid=731", root_cause_id="RC1", evidence_ids=["E1"],
               text="由应用负责人核对后提交或回滚该事务")
    end = dict(kind="结束会话", executor="DBA", target="pid=731", root_cause_id="RC1", evidence_ids=["E1"],
               approval="需要且已取得", text="由 DBA 结束会话")
    judgment = StructuredJudgment.from_dict({"status": "confirmed", "root_cause": root, "actions": [app]})
    assert len(manual_fallbacks(judgment, ledger)) == 1
    assert manual_fallbacks(replace(judgment, actions=StructuredJudgment.from_dict(
        {"status": "confirmed", "root_cause": root, "actions": [app, end]}).actions), ledger) == []
    assert manual_fallbacks(replace(judgment, status="potential"), ledger) == []


class _Runner:
    def __init__(self, rows):
        self.rows = rows

    def run(self, name, values=None):
        return list(self.rows.get(name, ()))


def _rows(holder_state):
    holder, waiter = "UPDATE s.t SET v = v + 1 WHERE id = 1", "UPDATE s.t SET v = 2 WHERE id = 1"
    pair = dict(holder_pid="7", holder_sessionid="7", holder_state=holder_state, holder_query=holder,
                holder_app="app-b", holder_mode="ExclusiveLock", waiter_mode="ShareLock", locktype="transactionid",
                lock_object="", locktag="x:1", waiter_pid="8", waiter_sessionid="8", waiter_app="app-a",
                waiter_query=waiter, waiter_wait_s="120.0", holder_xact_age_s="900.0")
    sessions = [dict(sessionid="8", pid="8", state="active", block_sessionid="7", client_connection="1",
                     app_name="app-a", query_sample=waiter, query_sec="120.0", wait_status="acquire lock"),
                dict(sessionid="7", pid="7", state=holder_state, block_sessionid="0", client_connection="0",
                     app_name="app-b", query_sample=holder, query_sec="900.0", wait_status="none")]
    return {"lockwait.chain": [dict(sessionid="8", block_sessionid="7")], "lockwait.pairs": [pair],
            "emergency.snapshot_capture": sessions}


@pytest.mark.parametrize("state, hinted", [("idle in transaction", True), ("active", False)])
def test_triage_summary_marks_the_relief_choice_in_one_phrase(tmp_path, state, hinted):
    result = pack.collect_triage(_Runner(_rows(state)), query_text="更新卡住，是被什么挡住了？",
                                 kb_dir=tmp_path / "none", detail_dir=tmp_path)
    text = summary.render_triage_summary(result)
    relief = [line for line in text.splitlines() if line.startswith("处置 ") and line.endswith(MANUAL_HINT)]
    assert len(relief) == (1 if hinted else 0)
    assert len(text.encode("utf-8")) <= summary.MAX_SUMMARY_BYTES
