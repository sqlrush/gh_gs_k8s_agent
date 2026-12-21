"""证据门:别的对象的读数放在 evidence_ids 里(v1.7.2 rc9,grounding.proof_errors / _context_reading / _scope_ids)。

rc8 的退回说明要模型「别的对象的读数放进 evidence_ids」,对象核对却连 evidence_ids 一起核,照做了又被退回。守这几条:
  · 确证四条件照旧只认与根因同一对象的读数(引了别的对象照旧退回,说法不变);
  · 只在 evidence_ids 里、根因文字点到了它的对象的读数(参数现值、概况这类出处)放行;
    根因文字没点到的(混进来的无关记录)照旧退回,说法改成「只放根因文字点到其对象的那几条」,不再自相矛盾;
  · 处置范围不借这类读数的对象:已确证根因挂的处置引它、或指向它的对象,照旧退回(gate 传 confirmed);
    不带 evidence_ids 的处置按根因自己的读数核对,不因为 evidence_ids 里有这类读数被判「未引用」。
样例是手工构造的,对象名与取值与任何回放场景无关。
"""
from common.evidence import grounding
from common.evidence.gate import validate
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import ActionItem, StructuredJudgment

WL = "record:gaussdb-whitelist run"
AT = "2026-12-16 14:05:00"
NOW = {"begin": "now", "end": "now", "mode": "now"}
QUERY = "应用连库一直报连接数超限，新连接建不上，帮我看看卡在哪"
LIMIT = EvidenceItem("E3", WL, "此刻（检查于 %s），条目 #7001：datname=ledgerdb，encoding=UTF8 的 datconnlimit = 40"
                     "（整行：datconnlimit=40，datname=ledgerdb，encoding=UTF8）" % AT, category="白名单条目 #7001 库",
                     metric="datconnlimit", value=40, objects=("datname=ledgerdb，encoding=UTF8",), ts=AT)
TOTAL = EvidenceItem("E4", WL, "此刻（检查于 %s），条目 #7002：datname=ledgerdb 的 conns = 40（整行：conns=40，datname=ledgerdb）" % AT,
                     category="白名单条目 #7002 连接", metric="conns", value=40, objects=("datname=ledgerdb",), ts=AT)
SETTING = EvidenceItem("E5", "record:gaussdb-config", "此刻（检查于 %s），参数现值：max_connections 的 现值 = 500" % AT,
                       category="参数现值", metric="现值", value="500", objects=("max_connections",), ts=AT)
HOLDER = EvidenceItem("E6", "triage.lock_chain", "会话 pid=7731 持锁 300 秒，阻塞 2 个会话", category="lock",
                      metric="lock_hold_s", value=300, objects=("pid=7731",), ts=AT)
LEDGER = EvidenceLedger("20261216-140500-abcdefabcdef", "inst__db", "openGauss 主备", items=(LIMIT, TOTAL, SETTING, HOLDER),
                        query_text=QUERY, eval_window=dict(NOW))
CHECK = {"exists_ids": ["E4"], "time_match_ids": ["E4"], "magnitude_ids": ["E4"], "chain_closed_ids": ["E4", "E3"]}
MECHANISM = "ledgerdb 此刻连接 40 个，等于库级上限 datconnlimit=40"


def _judgment(evidence_ids, mechanism=MECHANISM, check=None, actions=()):
    return StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [{
        "id": "R1", "title": "ledgerdb 库级连接上限已用满", "app_view": "新连接建不上", "primary_object": "datname=ledgerdb",
        "db_mechanism": mechanism, "evidence_ids": list(evidence_ids), "confirm_check": dict(check or CHECK)}],
        "kb_adoption": {"precedent_note": "知识库无匹配先例"}, "actions": list(actions)})


def _root(*args, **kwargs):
    return _judgment(*args, **kwargs).confirmed_root_causes()[0]


def _cross(root):
    return [text for _field, text in grounding.proof_errors(root, LEDGER) if text.startswith(grounding.CROSS_OBJECT)]


def _action(evidence_ids, target, text):
    return {"root_cause_id": "R1", "priority": "P1", "text": text, "target": target, "evidence_ids": list(evidence_ids),
            "kind": "复查观察", "why": "核对连接占用", "verify": "复查连接数", "risk_reason": "只读核对，无变更", "manual": True}


# ── 证据门 ────────────────────────────────────────────────────────

def test_a_reading_the_root_text_uses_may_sit_in_evidence_ids():
    mechanism = MECHANISM + "；实例级 max_connections=500 还没到顶"
    assert _cross(_root(["E4", "E3", "E5"], mechanism=mechanism)) == [], "照退回说明放进 evidence_ids 的出处不再被退回"


def test_an_unrelated_record_mixed_into_evidence_ids_is_still_rejected():
    (message,) = _cross(_root(["E4", "E3", "E6"]))
    assert "E6 的对象是 pid=7731" in message and grounding.CROSS_CONTEXT in message
    assert "别的对象的读数放进 evidence_ids" not in message, "不再叫模型放进它已经在的地方"


def test_another_objects_reading_in_a_condition_is_still_rejected():
    check = dict(CHECK, exists_ids=["E4", "E5"])
    mechanism = MECHANISM + "；实例级 max_connections=500 还没到顶"
    (message,) = _cross(_root(["E4", "E3", "E5"], mechanism=mechanism, check=check))
    assert "E5 的对象是 max_connections" in message and grounding.CROSS_CONDITION in message


# ── 处置范围 ──────────────────────────────────────────────────────

def test_an_action_cannot_borrow_the_object_of_a_context_reading():
    mechanism = MECHANISM + "；实例级 max_connections=500 还没到顶"
    root = _root(["E4", "E3", "E5"], mechanism=mechanism)
    act = ActionItem.from_dict(_action(["E5"], "max_connections", "复查实例 max_connections 的占用"))
    assert grounding.action_scope_error(act, root, LEDGER, confirmed=True).startswith("建议未引用与所挂根因对应的实测记录")
    assert not grounding.action_scope_error(act, root, LEDGER).startswith("建议未引用"), "没传 confirmed 时与 rc8 一致"


def test_an_action_without_evidence_ids_uses_the_roots_own_readings():
    mechanism = MECHANISM + "；实例级 max_connections=500 还没到顶"
    root = _root(["E4", "E3", "E5"], mechanism=mechanism)
    act = ActionItem.from_dict(_action([], "datname=ledgerdb", "复查 ledgerdb 的连接占用"))
    error = grounding.action_scope_error(act, root, LEDGER, confirmed=True)
    assert not error.startswith("建议未引用"), error


def test_the_gate_applies_the_action_scope_to_confirmed_roots():
    mechanism = MECHANISM + "；实例级 max_connections=500 还没到顶"
    borrowing = _action(["E5"], "max_connections", "复查实例 max_connections 的占用")
    result = validate(LEDGER, _judgment(["E4", "E3", "E5"], mechanism=mechanism, actions=[borrowing]))
    rules = {v.rule for v in result.violations}
    assert "gate3.action_scope" in rules
    assert not any(v.message.startswith(grounding.CROSS_OBJECT) for v in result.violations)
    own = _action(["E4"], "datname=ledgerdb", "复查 ledgerdb 的连接占用")
    result = validate(LEDGER, _judgment(["E4", "E3", "E5"], mechanism=mechanism, actions=[own]))
    assert "gate3.action_scope" not in {v.rule for v in result.violations}, result.violations
