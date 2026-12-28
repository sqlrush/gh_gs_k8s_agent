"""「P0 止血没奏效时的下一步」(knowledge.manual_brief / manual_paragraphs)补上回退(v1.7.7,配合 WP2 的五要素)。

WP2 给每类生产变更补了回退(action_defaults.ROLLBACK),结束会话是「撤不回来：未提交的改动会回滚，执行前要应用方确认
可以放弃」。首诊内置的人工后备(DBA 人工结束 / 断开该会话)在写作素材和交付正文里有执行人、审批、代价、所据记录,唯独
没有回退,结束会话又正是撤不回来的那一类。钉住:素材里这条后备带「回退=」、交付正文带「关于回退，」,措辞与
ROLLBACK["结束会话"] 逐字相同(两处同一个常量,不各写一份);首诊摘要那句提示不变。"""
from common.evidence import EvidenceItem, EvidenceLedger, prepare_submission, render_writing_brief
from common.evidence.action_defaults import ROLLBACK
from common.evidence.public_answer import render_public_answer
from common.triage import knowledge
from common.triage.candidates import action_candidates

END_ROLLBACK = ROLLBACK["结束会话"]


def _ledger():
    row = EvidenceItem("E1", "triage.lock_chain",
                       "阻塞根会话 731(batch, state=idle in transaction，事务已持续 30.0s) 挡住 40 个等待会话",
                       metric="root_waiters", value=40, objects=("731", "batch"))
    return EvidenceLedger("L", "demo", "demo｜openGauss 5.0.3，主库", items=(row,), query_text="更新卡住")


def _submit(ledger):
    relief = next(row for row in action_candidates(ledger) if row["action"]["role"] == "止血")
    return prepare_submission(ledger, {"status": "confirmed", "root_causes": [{"candidate_id": "E1"}],
                              "actions": [{"root_cause_id": "RC1", "candidate_id": relief["candidate_id"]}],
                              "kb_adoption": {"precedent_matched": False}})


def test_the_fallback_in_the_writing_brief_states_it_cannot_be_undone():
    ledger = _ledger()
    result = _submit(ledger)
    assert result.result.ok, result.result.violations
    facts = render_writing_brief(ledger, result).split("### 正文禁提")[0]
    block = facts.split("P0 止血没奏效时的下一步", 1)[1].split("\n- ", 1)[0]
    assert "  回退=" + END_ROLLBACK in block.splitlines(), block
    assert block.index("前置要求=") < block.index("回退=") < block.index("实施方式=")


def test_the_delivered_fallback_paragraph_states_it_cannot_be_undone():
    answer = render_public_answer(_submit(_ledger()))
    para = answer.split("**止血（P0）的后备**", 1)[1].split("**根治（P1）**", 1)[0]
    assert "关于回退，" + END_ROLLBACK + "。" in para, para
    assert para.index("采取这一步前") < para.index("关于回退")


def test_memory_hog_fallback_uses_the_same_rollback_wording():
    option = {"evidence_id": "E5", "target": "pid=7001", "condition": "取消该查询后 1 分钟内会话仍不退出",
              "executor": "DBA", "operation": "人工断开该会话", "consequence": "这次执行的结果作废", "approval": "须取得针对此会话的审批"}
    assert "  回退=" + END_ROLLBACK in knowledge.manual_brief([option])
    assert "关于回退，" + END_ROLLBACK + "。" in knowledge.manual_paragraphs([option])[0]
