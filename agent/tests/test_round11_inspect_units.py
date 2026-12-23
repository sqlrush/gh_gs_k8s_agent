from dataclasses import replace

from common.evidence.gate import GateViolation
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.renderer import _format_evidence_detail, render_degraded_inconclusive
from common.triage import window_sql

ROW = EvidenceItem("E19", window_sql.HISTORY_SOURCE, "不应回显的 SQL" + window_sql.MISEST_CLAUSE % ("txn_test", 17, 53380),
                   objects=("5183", "orders.txn_test"),
                   value={"sql_id": "5183", "before_ms": 850.2, "during_ms": 9278.1})
LEDGER = EvidenceLedger("L", "db", "", items=(ROW,), inspect={"sparse": True})


def test_inspection_retains_same_statement_hypothesis_when_a_case_is_unverified():
    kb = GateViolation("kb_adoption", "gate4.precedent_not_adopted", "未核实")
    result = render_degraded_inconclusive(LEDGER, violations=(kb,))
    assert all(word in result for word in ("5183", "txn_test", "17 行", "53380 行", "850.2 ms", "9278.1 ms",
                                          "可能", "统计信息滞后", "下次执行", "仍可能", "采集", "案例"))
    assert "不应回显" not in result and "ANALYZE" not in result and "还不能确定" in result


def test_no_recurring_plan_without_a_measured_shift_for_this_statement():
    for item in (replace(ROW, confirmed=False), replace(ROW, source="kb.doc"),
                 replace(ROW, summary="无估算"), replace(ROW, objects=("5184",)),
                 replace(ROW, objects=("5183", "orders.not_txn_test"))):
        assert "下次执行" not in render_degraded_inconclusive(replace(LEDGER, items=(item,)))
    assert "下次执行" not in render_degraded_inconclusive(replace(LEDGER, inspect={}))


def test_raw_memory_unit_is_scoped_to_source_and_metric():
    def detail(metric, value, src="triage.running_mem"):
        it = EvidenceItem("E9", src, "内存快照", metric=metric, value=value)
        return "".join(_format_evidence_detail([it.id], {it.id: it}))

    assert "实测值=4201.0 MB" in detail("running_sql_mem", 4201.0)
    assert "实测值=95.1%" in detail("dynamic_memory_pct", 95.1)
    assert "MB" not in detail("running_sql_mem", 4201.0, "api:other")
    assert "MB MB" not in detail("running_sql_mem", "4201 MB")
