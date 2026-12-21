"""写作素材 · 用户点名问到的读数不进「正文禁提」(common/evidence/asked_readings.py、renderer.py,v1.7.2 rc9)。

机制:确证四条件只认与根因同一对象的读数。用户问「是不是实例级参数不够」、根因却落在库级上限时,实例那条连接读数
没被根因引用,原先整条列进「正文禁提」,回答就没法用它排除实例级。现在用户原话点到的参数名 / 对象名、所引读数又
没涉及的,这些读数单列一节写进正文,只用于回答和排除;无关对象的读数照旧禁提;确证条件照旧不能跨对象。
样例是手工构造的通用假名字。
"""
from common.evidence import asked_readings, grounding, renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.submission import prepare_submission
from test_gate_saturation_units import AT, _db_limit, _db_total, _root, _wl

ASKED = "应用新节点连不上库，报连接数超限。是不是 max_connections 不够了？要不要调大？"
PLAIN = "应用新节点连不上库，报连接数超限，帮我看看卡在哪"
MIX = EvidenceItem("E8", "triage.conn_mix", "此刻客户端连接共 120 个（不含内核后台线程），连接使用率 12.0%"
                   "（120 / max_connections = 1000），按状态：空闲 100、活跃 20", category="connection",
                   metric="connections_total", value=120, ts=AT)
OTHER_DB = _wl("E9", "7002", "datname=archivedb", "conns", 12)
TIMEOUT = EvidenceItem("E10", "record:gaussdb-config", "此刻，参数现值：statement_timeout 的 现值 = 0",
                       category="参数现值", metric="现值", value="0", objects=("statement_timeout",), ts=AT)
JUDGMENT = {"status": "confirmed", "root_causes": [{
    "primary_object": "datname=ledgerdb", "title": "", "db_mechanism": "", "evidence_ids": ["E4", "E3"],
    "confirm_check": {"exists_ids": ["E4"], "time_match_ids": ["E4"], "magnitude_ids": ["E4"],
                      "chain_closed_ids": ["E4", "E3"]}}], "actions": []}


def _ledger(query, *extra):
    return EvidenceLedger("20261216-140500-abcdefabcdef", "inst__db", "openGauss 主备",
                          items=(_db_limit(), _db_total(), MIX, OTHER_DB, TIMEOUT, *extra), query_text=query,
                          eval_window={"begin": "now", "end": "now", "mode": "now"})


def _brief(query, *extra):
    ledger = _ledger(query, *extra)
    checked = prepare_submission(ledger, JUDGMENT)
    assert checked.result.ok, checked.result.violations
    head, _, excluded = renderer.render_writing_brief(ledger, checked).partition("### 正文禁提")
    return head, excluded


def test_the_asked_instance_reading_is_written_and_not_banned():
    head, excluded = _brief(ASKED)
    assert asked_readings.ASKED_HEAD in head and "- [E8] " + MIX.summary in head
    assert MIX.summary not in excluded


def test_readings_of_unrelated_objects_stay_banned():
    head, excluded = _brief(ASKED)
    assert "datname=archivedb" in excluded and "statement_timeout" in excluded
    assert "[E9]" not in head and "[E10]" not in head


def test_without_the_name_in_the_question_nothing_changes():
    head, excluded = _brief(PLAIN)
    assert asked_readings.ASKED_HEAD not in head
    assert MIX.summary in excluded


def test_a_name_already_covered_by_the_cited_readings_is_not_listed_again():
    ledger = _ledger("是不是 datconnlimit 到顶了？")
    assert asked_readings.asked_lines(ledger, {"E3", "E4"}) == ([], set())


def test_only_the_latest_few_are_listed_but_none_is_banned():
    later = [EvidenceItem("E%d" % n, "triage.conn_mix", "客户端连接共 %d 个（%d / max_connections = 1000）" % (n, n),
                          category="connection", metric="connections_total", value=n, ts=AT) for n in (11, 12)]
    lines, ids = asked_readings.asked_lines(_ledger(ASKED, *later), {"E3", "E4"})
    assert ids == {"E8", "E11", "E12"}
    assert [line[:5] for line in lines[2:]] == ["- [E1", "- [E1"] and len(lines) == 2 + asked_readings.ASKED_SHOWN


def test_identifiers_are_matched_as_whole_names():
    assert asked_readings.asked_names("是不是 max_connections 不够，还是 t_ord 表？") == {"max_connections", "t_ord"}
    near = EvidenceItem("E11", "record:gaussdb-config", "此刻，参数现值：max_connections_per_role 的 现值 = 5",
                        category="参数现值", metric="现值", value="5", objects=("max_connections_per_role",), ts=AT)
    ledger = EvidenceLedger("L", "k", "", items=(near,), query_text=ASKED)
    assert asked_readings.asked_items(ledger, set()) == []


def test_the_chain_still_cannot_borrow_the_instance_reading():
    ledger = _ledger(ASKED)
    fields = [field for field, _ in grounding.proof_errors(_root("datname=ledgerdb", "E4", "E3", chain=["E8", "E3"]),
                                                            ledger)]
    assert "confirm_check.chain_closed_ids" in fields
    borrowed = {**JUDGMENT, "root_causes": [{
        **JUDGMENT["root_causes"][0], "evidence_ids": ["E8", "E3"],
        "confirm_check": {"exists_ids": ["E8"], "time_match_ids": ["E8"], "magnitude_ids": ["E8"],
                          "chain_closed_ids": ["E8", "E3"]}}]}
    assert not prepare_submission(ledger, borrowed).result.ok
