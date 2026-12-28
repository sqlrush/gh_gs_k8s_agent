"""写作素材:还不能确定根因、但本问题提交了白名单申请时,按判读结果写附条件的处置方向(v1.7.2 rc8)。

守这几条:
  · 有申请时,写作要求在「严禁输出 P0/P1 处置」那一行后面紧跟 INCONCLUSIVE_STATEMENT_RULE、INCONCLUSIVE_PROPOSAL_RULE
    、DISPOSAL_RULE 与回退那一句(action_defaults.DIRECTION_RULE,v1.7.7 P5):授权 / 维护类的例外单独成条、
    排在「不写具体语句」之前,给照抄句式(v1.7.3 rc8);
    按申请区块的判读结果各写一句附条件的处置方向、写明由谁经审批后人工执行,其余不写具体语句;
  · 没有申请时写作要求与之前逐字一致(不写处置);
  · 新句子不带题目专有词。
"""
from dataclasses import replace

from common.evidence import renderer, wl_proposals
from common.evidence.action_defaults import DIRECTION_RULE
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.renderer import (DISPOSAL_RULE, INCONCLUSIVE_PROPOSAL_RULE, INCONCLUSIVE_STATEMENT_RULE,
                                      render_writing_views)
from common.evidence.submission import prepare_submission

AT = "2026-12-18 09:00:00"
NO_HIGH = "严禁输出 P0/P1 处置。"
INCONCLUSIVE = {"status": "inconclusive", "inconclusive": {
    "confirmed_so_far": "连接数 480，上限 500", "missing_evidence": "还差按应用拆开的连接数",
    "next_step": "导入申请的白名单条目后再问一次"}}


def _ledger(*proposals):
    item = EvidenceItem("E1", "triage.connections", "此刻连接数 480，上限 500", category="connections",
                        metric="connections", value=480, objects=("实例",), ts=AT)
    return EvidenceLedger("20261218-090000-abcdefabcdef", "inst__db", "openGauss 单机", items=(item,),
                          query_text="新起的服务连不上库，帮我看看", wl_proposals=tuple(proposals))


def _proposal():
    return wl_proposals.entry_of({"proposal_id": "P-20261218-3f9a2c", "sql": "SELECT 1", "answer_block": "",
                                  "decides": "某个应用占满连接时，是它的连接池上限设大了"})


def _instructions(ledger):
    sub = prepare_submission(ledger, INCONCLUSIVE)
    assert sub.result.ok, sub.result.violations
    _md, sections = render_writing_views(ledger, sub)
    return sections[1]


def test_with_a_proposal_each_reading_outcome_gets_a_conditional_direction():
    text = _instructions(_ledger(_proposal()))
    lines = text.splitlines()
    first = next(i for i, line in enumerate(lines) if line.endswith(NO_HIGH))
    assert lines[first + 1:first + 5] == [INCONCLUSIVE_STATEMENT_RULE, INCONCLUSIVE_PROPOSAL_RULE, DISPOSAL_RULE,
                                          DIRECTION_RULE], \
        "紧跟在严禁 P0/P1 那一行后面,例外排在「不写具体语句」之前"
    assert "按申请区块的判读结果，各写一句附条件的处置方向" in INCONCLUSIVE_PROPOSAL_RULE
    assert "写明由谁经审批后人工执行" in INCONCLUSIVE_PROPOSAL_RULE and "其余不写具体语句" in INCONCLUSIVE_PROPOSAL_RULE
    assert "照抄「若……，由 DBA 经审批后人工执行：`语句`」" in INCONCLUSIVE_STATEMENT_RULE
    assert "不写具体语句" not in INCONCLUSIVE_STATEMENT_RULE
    assert NO_HIGH in text, "仍然不写 P0/P1"


def test_without_a_proposal_the_instructions_are_unchanged():
    plain = _instructions(_ledger())
    assert INCONCLUSIVE_PROPOSAL_RULE not in plain and DISPOSAL_RULE not in plain and DIRECTION_RULE not in plain
    with_one = _instructions(_ledger(_proposal()))
    added = (INCONCLUSIVE_STATEMENT_RULE, INCONCLUSIVE_PROPOSAL_RULE, DISPOSAL_RULE, DIRECTION_RULE)
    removed = with_one.replace("".join(rule + "\n" for rule in added), "")
    extra = [wl_proposals.MATERIAL_RULE, wl_proposals.CITE_RULE]
    assert [line for line in removed.splitlines() if line not in extra] == plain.splitlines(), \
        "除了这两句和申请本来就有的说明,其余逐字不变"


def test_the_brief_itself_only_adds_the_rule_when_proposals_exist():
    judgment = prepare_submission(_ledger(), INCONCLUSIVE).judgment
    _lines, _excluded, plain = renderer._render_inconclusive_brief(_ledger(), judgment)
    _lines, _excluded, with_one = renderer._render_inconclusive_brief(replace(_ledger(), wl_proposals=(_proposal(),)),
                                                                      judgment)
    rules = (INCONCLUSIVE_STATEMENT_RULE, INCONCLUSIVE_PROPOSAL_RULE, DISPOSAL_RULE, DIRECTION_RULE)
    assert [line for line in with_one if line not in rules] == plain


def test_new_wording_carries_no_test_words():
    for rule in (INCONCLUSIVE_STATEMENT_RULE, INCONCLUSIVE_PROPOSAL_RULE):
        assert not any(word in rule for word in ("评测", "mock", "题号", "备库", "连接")), rule
