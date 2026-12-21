"""写作素材:白名单读数括注的「整行」不照抄成「列名=值」(v1.7.2 rc8)。

守这几条:
  · 台账里有白名单读数时,潜在根因、已确证根因的写作要求在 GROUNDING_RULE 后面紧跟 WL_ROW_RULE,只出现一次;
  · 台账里没有白名单读数时写作要求逐字不变;
  · 这句不要求删掉列名,列名紧挨着值、不加括号(rc9 二轮;原来允许放进括号);示例不写具体数字;
  · 新句子不带题目专有词。
"""
import re

from common.evidence import readings, renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.renderer import GROUNDING_RULE, WL_ROW_RULE, render_writing_views
from common.evidence.submission import prepare_submission

WL = "record:" + readings.WL_SOURCE
ENTRY = "白名单条目 #8101 后台写统计"
AT = "2026-12-18 10:00:00"
ROW = "buffers_backend=4800，buffers_clean=900，maxwritten_clean=12"
QUERY = "这两天写入一多就卡，帮我看看是不是刷脏跟不上"


def _wl_row(eid, metric, value):
    return EvidenceItem(eid, WL, "%s 那一刻，条目 #8101：实例 的 %s = %s（整行：%s）" % (AT, metric, value, ROW),
                        category=ENTRY, metric=metric, value=value, objects=("实例",), ts=AT)


def _skill_row(eid="E1"):
    return EvidenceItem(eid, "triage.io", "%s 那一刻，实例 的 IO 等待占比 = 38%%" % AT, category="io", metric="io_wait_pct",
                        value=38, objects=("实例",), ts=AT)


def _ledger(*items):
    return EvidenceLedger("20261218-100000-abcdefabcdef", "inst__db", "openGauss 单机", items=tuple(items),
                          query_text=QUERY)


def _potential(evidence):
    return {"status": "potential", "root_causes": [{
        "primary_object": "实例", "title": "后端进程自己刷脏页偏多", "evidence_ids": list(evidence),
        "missing": "还差刷脏偏多与写入变慢时刻的逐次对应"}]}


def _breakdown_ledger():
    """分项悬殊、统计区间覆盖故障时期的白名单读数:能按已确证交(与 test_writing_confirmed_breakdown_units 同一形态)。"""
    row = "datname=orders，confl_snapshot=412，confl_lock=3，confl_bufferpin=0，confl_deadlock=0"
    entry = "白名单条目 #8021 冲突计数"

    def reading(eid, metric, value):
        return EvidenceItem(eid, WL, "%s 那一刻，条目 #8021：datname=orders 的 %s = %s（整行：%s）" % (AT, metric, value, row),
                            category=entry, metric=metric, value=value, objects=("datname=orders",), ts=AT)
    overview = EvidenceItem("E1", WL, "%s 那一刻，%s：结果 1 行" % (AT, entry), category=entry, metric=readings.WL_OVERVIEW,
                            value=1, objects=("实例",), ts=AT)
    reset_at = "2026-12-07 06:53:00"
    reset = EvidenceItem("E9", "record:gaussdb-changes", "统计重置那一刻，变更概况：实例 的 统计重置时刻 = %s" % reset_at,
                         category="变更概况", metric=readings.RESET_METRIC, value=reset_at, objects=("实例",), ts=reset_at)
    items = (overview, reading("E2", "confl_snapshot", 412), reading("E3", "confl_lock", 3), reset)
    return EvidenceLedger("20261218-100000-abcdefabcdef", "inst__db", "openGauss 主备", items=items,
                          query_text="这几天备库上的报表查询老是被取消，帮我看看原因")


def _confirmed():
    return {"status": "confirmed", "root_causes": [{
        "primary_object": "datname=orders", "title": "confl_snapshot=412", "db_mechanism": "confl_snapshot=412，confl_lock=3",
        "evidence_ids": ["E2", "E3"],
        "confirm_check": {"exists_ids": ["E2"], "time_match_ids": ["E9"], "magnitude_ids": ["E2"],
                          "chain_closed_ids": ["E2"]}}]}


def _instructions(ledger, raw):
    sub = prepare_submission(ledger, raw)
    assert sub.result.ok, sub.result.violations
    _md, sections = render_writing_views(ledger, sub)
    return sections[1].splitlines()


def _right_after_grounding(lines):
    at = lines.index(GROUNDING_RULE)
    return lines[at + 1] == WL_ROW_RULE and lines.count(WL_ROW_RULE) == 1


def test_potential_with_whitelist_readings_gets_the_rule_once_after_grounding():
    ledger = _ledger(_skill_row(), _wl_row("E2", "buffers_backend", 4800), _wl_row("E3", "buffers_clean", 900))
    assert _right_after_grounding(_instructions(ledger, _potential(("E1", "E2", "E3"))))


def test_confirmed_with_whitelist_readings_gets_the_rule_once_after_grounding():
    assert _right_after_grounding(_instructions(_breakdown_ledger(), _confirmed()))


def test_the_rule_follows_the_ledger_not_what_was_cited():
    ledger = _ledger(_skill_row(), _wl_row("E2", "buffers_backend", 4800))
    assert _right_after_grounding(_instructions(ledger, _potential(("E1",)))), "台账里有白名单读数就带上"


def test_without_whitelist_readings_the_instructions_are_unchanged():
    plain = _instructions(_ledger(_skill_row()), _potential(("E1",)))
    assert GROUNDING_RULE in plain and WL_ROW_RULE not in plain
    with_wl = _instructions(_ledger(_skill_row(), _wl_row("E2", "buffers_backend", 4800)), _potential(("E1",)))
    assert [line for line in with_wl if line != WL_ROW_RULE] == plain, "除了这一句,其余逐字不变"


def test_the_helper_returns_a_new_list_and_leaves_rules_without_grounding_alone():
    ledger = _ledger(_wl_row("E1", "buffers_backend", 4800))
    original = ["- 甲", GROUNDING_RULE, "- 乙"]
    added = renderer._with_row_rule(original, ledger)
    assert added == ["- 甲", GROUNDING_RULE, WL_ROW_RULE, "- 乙"] and original == ["- 甲", GROUNDING_RULE, "- 乙"]
    assert renderer._with_row_rule(["- 甲"], ledger) == ["- 甲"], "没有 GROUNDING_RULE 的写作要求不加"


def test_column_names_may_stay_next_to_the_value():
    # (v1.7.2 rc9 二轮)原来允许列名放进括号,被写成「库级连接上限（列名）为 N」,列名和值隔开了:改成紧挨着值、不加括号
    assert "要带时写成「中文说法 列名 为 值」，紧挨着值、不加括号" in WL_ROW_RULE and "不照抄「列名=值」的写法" in WL_ROW_RULE
    assert "括号里" not in WL_ROW_RULE
    assert "删" not in WL_ROW_RULE, "不要求删掉列名"
    assert not re.search(r"\d", WL_ROW_RULE), "示例不写具体数字,免得被当成读数照搬"


def test_new_wording_carries_no_test_words():
    assert not any(word in WL_ROW_RULE for word in ("评测", "mock", "题号"))
