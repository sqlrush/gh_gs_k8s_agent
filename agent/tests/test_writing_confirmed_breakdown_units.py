"""写作素材:分项对比确证的根因按已确证的口吻写(v1.7.2 rc7 复盘)。

守这几条:
  · 「读数口径」里的分项对比跟着结论状态走:这组对比是已确证根因因果闭环引用的读数时给两句照抄的原话
    (「确认是 <主导列名>」「<其余各项列名=原值> 可以排除」,运行时填好,v1.7.3 rc8),
    潜在根因或只是顺带引用时照旧写「主要来源」;
  · 已确证、且因果闭环是分项悬殊的读数时,写作要求多一句确定程度(开头写「确认是」、排除依据带原值、逐次对应放进下一步);
    别的已确证根因(锁、慢 SQL 这类)写作要求与之前逐字一致;
  · 有白名单申请时,写作要求多一句:正文提到申请只写编号和要取什么,不复述申请 SQL 的时间范围和判读规则里的时刻;
  · 新句子不带题目专有词。
"""
from dataclasses import replace

from common.evidence import readings, renderer, wl_proposals
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.renderer import CERTAINTY_RULE, CONFIRMED_CERTAINTY_RULE, render_writing_brief, render_writing_views
from common.evidence.schema import StructuredJudgment
from common.evidence.submission import prepare_submission

WL = "record:gaussdb-whitelist run"
ENTRY = "白名单条目 #8021 冲突计数"
AT = "2026-12-16 14:05:00"
RESET = "2026-12-07 06:53:00"
DB = "datname=orders"
ROW = "datname=orders，confl_snapshot=412，confl_lock=3，confl_bufferpin=0，confl_deadlock=0"
QUERY = "这几天备库上的报表查询老是被取消，帮我看看原因"


def _row(eid, metric, value):
    return EvidenceItem(eid, WL, "%s 那一刻，条目 #8021：%s 的 %s = %s（整行：%s）" % (AT, DB, metric, value, ROW),
                        category=ENTRY, metric=metric, value=value, objects=(DB,), ts=AT)


def _reset():
    return EvidenceItem("E9", "record:gaussdb-changes", "统计重置那一刻，变更概况：实例 的 统计重置时刻 = %s" % RESET,
                        category="变更概况", metric=readings.RESET_METRIC, value=RESET, objects=("实例",), ts=RESET)


def _overview():
    return EvidenceItem("E1", WL, "%s 那一刻，%s：结果 1 行" % (AT, ENTRY), category=ENTRY, metric=readings.WL_OVERVIEW,
                        value=1, objects=("实例",), ts=AT)


def _ledger(*extra):
    items = (_overview(), _row("E2", "confl_snapshot", 412), _row("E3", "confl_lock", 3), _reset()) + tuple(extra)
    return EvidenceLedger("20261216-140500-abcdefabcdef", "inst__db", "openGauss 主备", items=items, query_text=QUERY)


def _confirmed(chain=("E2",), timed=("E9",), evidence=("E2", "E3"), obj=DB):
    return {"status": "confirmed", "root_causes": [{
        "primary_object": obj, "title": "confl_snapshot=412", "db_mechanism": "confl_snapshot=412，confl_lock=3",
        "evidence_ids": list(evidence),
        "confirm_check": {"exists_ids": [chain[0]], "time_match_ids": list(timed), "magnitude_ids": [chain[0]],
                          "chain_closed_ids": list(chain)}}]}


def _potential():
    return {"status": "potential", "root_causes": [{
        "primary_object": DB, "title": "confl_snapshot=412", "evidence_ids": ["E2", "E3"],
        "missing": "还差被取消的查询与冲突时刻的逐次对应"}]}


def _brief(ledger, judgment):
    sub = prepare_submission(ledger, judgment)
    assert sub.result.ok, sub.result.violations
    return render_writing_brief(ledger, sub)


def _section(brief):
    return brief.split(readings.SECTION_TITLE, 1)[1].split("###", 1)[0]


SURE_TAIL = ("；confl_snapshot 远多于其余各项，这组对比是已确证根因的依据：开头照写「确认是 confl_snapshot」，"
             "排除时照写「confl_lock=3、confl_bufferpin=0、confl_deadlock=0 可以排除」")


def test_breakdown_line_follows_the_conclusion_status():
    cited = [_row("E2", "confl_snapshot", 412), _row("E3", "confl_lock", 3)]
    (plain,) = readings.breakdown_lines(cited)
    assert plain.endswith(readings.DOMINANT_NOTE % "confl_snapshot" + "。"), "潜在根因照旧写主要来源"
    (sure,) = readings.breakdown_lines(cited, confirmed_ids={"E2"})
    assert sure.endswith(SURE_TAIL + "。"), "列名与原值运行时填好,读数为 0 的也列"
    assert "主要来源" not in sure
    (other,) = readings.breakdown_lines(cited, confirmed_ids={"E7"})
    assert other == plain, "已确证根因没引这组对比时不改口吻"


def test_a_confirmed_breakdown_gets_the_certainty_rule():
    brief = _brief(_ledger(), _confirmed())
    assert CONFIRMED_CERTAINTY_RULE in brief and CERTAINTY_RULE not in brief
    assert SURE_TAIL in _section(brief)
    assert "确认是……" in CONFIRMED_CERTAINTY_RULE and "可以排除……" in CONFIRMED_CERTAINTY_RULE
    assert "原值" in CONFIRMED_CERTAINTY_RULE and "**下一步**" in CONFIRMED_CERTAINTY_RULE


def test_the_confirmed_note_names_the_column_and_keeps_each_value_next_to_its_column():
    note = readings._confirmed_note([("x_a", 412.0, "412"), ("x_b", 3.0, "3"), ("x_c", 0.0, "0")])
    assert note == "；x_a 远多于其余各项，这组对比是已确证根因的依据：开头照写「确认是 x_a」，排除时照写「x_b=3、x_c=0 可以排除」"
    two = readings._confirmed_note([("x_a", 9.0, "9"), ("x_b", 1.5, "1.5")])
    assert "「确认是 x_a」" in two and "「x_b=1.5 可以排除」" in two, "原值照取到的写法,不重算"


def test_a_potential_conclusion_keeps_the_main_source_wording():
    brief = _brief(_ledger(), _potential())
    assert CONFIRMED_CERTAINTY_RULE not in brief and CERTAINTY_RULE in brief
    assert readings.DOMINANT_NOTE % "confl_snapshot" in _section(brief)


def test_other_confirmed_conclusions_keep_their_instructions_verbatim():
    judgment = StructuredJudgment.from_dict(_confirmed())
    assert renderer._confirmed_instructions(judgment) == renderer._confirmed_instructions(judgment, False)
    with_rule = renderer._confirmed_instructions(judgment, True)
    assert with_rule[1] == CONFIRMED_CERTAINTY_RULE
    assert with_rule[:1] + with_rule[2:] == renderer._confirmed_instructions(judgment), "只多这一句,其余逐字不变"
    lock = EvidenceItem("E5", "triage.lock_chain", "会话 812 持有 orders 表的行锁，阻塞 3 个会话", category="lock",
                        metric="blocked_sessions", value=3, objects=("orders",), ts=AT)
    ledger = _ledger(lock)
    as_lock = StructuredJudgment.from_dict(_confirmed(chain=("E5",), timed=("E5",), evidence=("E5",), obj="orders"))
    assert not renderer._confirmed_by_breakdown(ledger, as_lock), "因果闭环不是分项对比"
    assert renderer._confirmed_by_breakdown(ledger, judgment)
    assert not renderer._confirmed_by_breakdown(ledger, StructuredJudgment.from_dict(_potential()))


def test_proposals_are_cited_by_id_without_restating_their_times():
    entry = wl_proposals.entry_of({"proposal_id": "P-20261216-3f9a2c", "sql": "SELECT 1", "answer_block": ""})
    ledger = replace(_ledger(), wl_proposals=(entry,))
    _md, sections = render_writing_views(ledger, prepare_submission(ledger, _potential()))
    instructions = sections[1]
    assert wl_proposals.MATERIAL_RULE + "\n" + wl_proposals.CITE_RULE in instructions
    assert "申请编号" in wl_proposals.CITE_RULE and "不复述申请 SQL 的时间范围和判读规则里的时刻" in wl_proposals.CITE_RULE
    _md, plain = render_writing_views(_ledger(), prepare_submission(_ledger(), _potential()))
    assert wl_proposals.CITE_RULE not in plain[1], "没有申请时不出这句"


def test_new_wording_carries_no_scene_words():
    for text in (CONFIRMED_CERTAINTY_RULE, readings.CONFIRMED_NOTE, wl_proposals.CITE_RULE):
        assert not any(word in text for word in ("备库", "冲突", "快照", "评测", "mock", "题号")), text
