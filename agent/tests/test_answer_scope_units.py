"""同次实测同一行才能计算，巡检的条件性预测不能写成已发生事实。"""
from common.evidence import playbook
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.skillrecord import whitelist
from common.inspect import readings


def _ledger(rows, confirmed=True):
    raw = whitelist.convert(dict(entry={"id": 35, "name": "site.counters"}, rows=rows, row_count=len(rows),
                                 fetched_at="2026-02-03 11:30:00", params={}))
    items = tuple(EvidenceItem.from_dict(dict(item, id=f"E{n}", source="record:gaussdb-whitelist run",
                                              kind="measured", confirmed=confirmed)) for n, item in enumerate(raw))
    return EvidenceLedger("L", "unit", "demo", query_text="处理导入后的故障", items=items)


def hints(rows, confirmed=True):
    return "\n".join(playbook.rules(_ledger(rows, confirmed)))


def test_sequence_does_not_round_the_gap_or_treat_last_as_next():
    sample = {"last_value": 931, "max_order_id": 1249, "is_called": "t", "increment_by": 7}
    text = hints([sample])
    assert "1249" in text and "931" in text and "318" in text and "938" in text
    assert "缓存" in text and "并发" in text
    assert "318" not in hints([sample], False)
    assert "318" not in hints([dict(sample, max_order_id=1052), dict(sample, last_value=1321)])
    assert "318" not in hints([dict(sample, max_item_id=1003)])


def test_next_sequence_value_needs_evidence_of_the_step_and_called_flag():
    row = {"last_value": 310, "max_id": 514}
    assert "204" in hints([row]) and "311" not in hints([row])
    assert "311" not in hints([dict(row, increment_by=1)])
    assert "311" not in hints([dict(row, increment_by=1, is_called="f")])


def test_object_scope_guidance_uses_named_columns_never_untrusted_cell_text():
    assert "首列" in hints([dict(child_table="child", fk_column="customer", has_leading_index="f")])
    assert "可用" in hints([dict(index_name="ix", index_usable="f")])
    assert "USAGE" in hints([dict(schema_name="s", schema_usage="f", can_read="t")])
    assert "首列" not in hints([dict(notes="child_table=s，has_leading_index=f")])


def test_inspection_keeps_two_lock_clocks_together_with_one_source():
    def entry(id_, summary, confirmed=True):
        return EvidenceItem.from_dict(dict(id=id_, source="triage.lock_chain", kind="measured",
                                           summary=summary, confirmed=confirmed, metric="root_waiters", value=1))
    tx, idle = "事务已持续 100.9s", "持锁方已空闲 88.1s"
    def out(*items):
        return readings.source_note(EvidenceLedger("L", "unit", "demo", items=items))
    text = out(entry("E2", tx+"，"+idle))
    assert "E2" in text and "100.9" in text and "88.1" in text and "空闲" in text
    assert "88.1" not in out(entry("E2", tx), entry("E3", idle))
    assert "88.1" not in out(entry("E2", tx+"，"+idle, False))
    assert "88.1" not in out(entry("E2", "事务已持续 35s，"+idle))
