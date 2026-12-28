"""降级收尾:证据本身不够(门 1 / 门 2 退回)时缺口写证据,不写知识库(v1.7.8,degraded.violation_family)。

现场:删父表记录变慢,判断按潜在根因提交,退回项是门 1(潜在根因引了未证实的候选线索)、门 2(所指对象不在所引实测里)
和门 4(先例没说清为什么不采用);收口挽救不了,降级稿只因为退回项里有门 4,就把缺口写成「还差把知识库案例「恢复
遗留的逻辑复制槽阻碍事务号回收」写明的适用条件与本次实测逐条对上」,下一步叫 DBA 去对照这条与问题无关的案例
(知识库命中里排第一的那条,判断里已写了不采用的理由)。
钉住:
  · 退回项里有门 1 / 门 2 时不按知识库类收尾,缺口和下一步回到线索与证据;
  · 只有门 4 / 门 5(知识库)时照旧点名知识库条目;只有先例未采用那一项时照旧;门 3(处置)照旧。"""
from common.evidence import degraded
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.renderer import GateViolation, render_degraded_inconclusive

UNRELATED = "恢复遗留的逻辑复制槽阻碍事务号回收"


def _ledger():
    item = EvidenceItem("E2", "record:gaussdb-health", "此刻，Locks：acct.t_customer 的 等待会话数 = 6", category="Locks",
                        metric="等待会话数", value=6, objects=("acct.t_customer",))
    hits = {"precedents": [{"id": "S2-1", "title": UNRELATED, "score": 1.1}], "rules": []}
    return EvidenceLedger("L", "node", "", items=(item,), query_text="删 acct.t_customer 的记录很慢", kb_hits=hits)


def test_evidence_violations_take_precedence_over_the_kb_family():
    rules = ["gate1.potential_evidence", "gate2.causal_support", "gate4.precedent_not_adopted"]
    assert degraded.violation_family(rules) == ""
    assert degraded.violation_family(["gate2.unsupported_object", "gate5.kb_cite"]) == ""


def test_kb_only_and_other_families_are_unchanged():
    assert degraded.violation_family(["gate4.precedent_not_adopted"]) == "precedent"
    assert degraded.violation_family(["gate4.precedent_not_adopted", "gate5.kb_cite"]) == "kb"
    assert degraded.violation_family(["gate3.guc_policy"]) == "action"
    assert degraded.violation_family([]) == ""


def test_degraded_answer_does_not_send_the_dba_to_an_unrelated_precedent():
    violations = [GateViolation("root_causes[0].evidence_ids", "gate1.potential_evidence", "无效编号"),
                  GateViolation("root_causes[0].primary_object", "gate2.causal_support", "对象不符"),
                  GateViolation("kb_adoption.not_adopted_reason", "gate4.precedent_not_adopted", "说明区别")]
    text = render_degraded_inconclusive(_ledger(), violations, cited=("E2",), primary=("acct.t_customer",))
    assert UNRELATED not in text and "还差把知识库" not in text and "对照知识库" not in text, text
    kb_only = render_degraded_inconclusive(_ledger(), violations[2:], cited=("E2",), primary=("acct.t_customer",))
    assert UNRELATED in kb_only


def test_render_with_session_closes_out_without_naming_the_unrelated_precedent(tmp_path, monkeypatch, capsys):
    """SKILL.md 原样写法(带 --session):剩余时间不够再修正时收口,退回项是门 2(所指对象不在所引实测里)+ 门 4,
    降级稿拿所引读数作线索,缺口不写成核对无关先例。"""
    import io
    import json
    import time
    from dataclasses import replace

    from common.evidence.ledger import save_ledger
    from test_evidence_probe_first_units import _diagnose

    mod = _diagnose(tmp_path, monkeypatch, "node")
    precedent = {"id": "S2-1", "title": UNRELATED, "primary_factor": "复制槽不推进,事务号回收不了", "score": 1.1,
                 "conclusion": "已确认", "distinguishing_evidence": "关键读数:复制槽 catalog_xmin 停在很久以前。"}
    ledger = replace(_ledger(), kb_hits={"precedents": [precedent]}, started_at=time.time() - 3600)
    path = save_ledger(ledger)
    judgment = {"status": "potential", "root_causes": [{
        "id": "R1", "title": "子表外键列缺少前导索引", "primary_object": "acct.t_invoice",
        "db_mechanism": "删父表记录时逐行扫子表", "evidence_ids": ["E2"], "missing": "还差执行计划"}],
        "kb_adoption": {"precedent_matched": False, "precedent_note": "与先例不同"}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(judgment, ensure_ascii=False)))
    code = mod.main(["render", "--session", "sn2uzwkrv64p", "--ledger", str(path), "--judgment=-"])
    out = capsys.readouterr().out
    assert code == 0 and "当前还不能确定根因" in out, out[-1500:]
    assert UNRELATED not in out and "对照知识库" not in out and "还差把知识库" not in out, out[-1500:]
