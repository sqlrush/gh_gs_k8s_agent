"""事务内空闲根会话的内置后备补上作业重跑的代价(v1.7.2 rc9,triage/knowledge.MANUAL_CONSEQUENCE)。

守这几条:
  · 后备的后果写明:未提交的改动会回滚、作业要重跑并核对重复入账;
  · 写作服务没出正文时的交付段落(没有 playbook.SESSION_END 那条写作要点)靠这一句交代全;
  · 写作素材里 SESSION_END 已写全三件代价,这里只是一个短提及:不带写给写作者的引子,比 SESSION_END 短;
  · 不是事务内空闲的根会话不出这条后备,也就没有这句后果。
样例沿用 test_triage_idle_manual_fallback_units 的手工台账。
"""
from common.evidence import render_writing_brief
from common.evidence.playbook import SESSION_END
from common.evidence.public_answer import render_public_answer
from common.triage.knowledge import MANUAL_CONSEQUENCE

from test_triage_idle_manual_fallback_units import _ledger, _submit

RERUN = ("未提交的改动会回滚", "作业要重跑", "重复入账")


def test_the_consequence_names_all_three_costs_and_stays_short():
    assert all(part in MANUAL_CONSEQUENCE for part in RERUN)
    assert "代价写全" not in MANUAL_CONSEQUENCE and len(MANUAL_CONSEQUENCE) < len(SESSION_END)


def test_the_fallback_paragraph_carries_the_rerun_cost():
    answer = render_public_answer(_submit(_ledger()))
    block = answer.split("**止血（P0）的后备**", 1)[1].split("**根治（P1）**", 1)[0]
    assert all(part in block for part in RERUN)


def test_the_brief_mentions_it_once_beside_the_full_session_end_rule():
    ledger = _ledger()
    brief = render_writing_brief(ledger, _submit(ledger))
    assert brief.count(MANUAL_CONSEQUENCE) == 1 and brief.count(SESSION_END) == 1


def test_an_active_root_has_no_fallback_and_no_rerun_sentence():
    ledger = _ledger(state="active")
    answer = render_public_answer(_submit(ledger))
    assert "的后备" not in answer and MANUAL_CONSEQUENCE not in answer
    assert MANUAL_CONSEQUENCE not in render_writing_brief(ledger, _submit(ledger))
