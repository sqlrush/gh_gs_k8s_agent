"""逐字比对前去掉千分位逗号(common/evidence/corrections.py _verbatim,v1.7.3 rc9)。

守这几条:
  · 根因标题、机制里的数字写成「8,123,456,789」「42,310」,实测里是不带逗号的同一个数(或反过来),照样算出自实测;
  · 只去掉千分位逗号:小数点保留(2.5 与 25 不是同一个数),数字不同的照旧判「所引来源未证实该表述」;
  · 逗号后面不是恰好三位数字的(「1,2」这类)不当千分位。
样例的对象与数值都是虚构的。
"""
from common.evidence import corrections
from common.evidence.ledger import EvidenceItem, EvidenceLedger

ROW = EvidenceItem.from_dict({"id": "E1", "source": "triage.demo", "kind": "measured", "category": "c", "metric": "catalog_xmin",
                              "value": 8123456789, "objects": ["slot_a"], "confirmed": True, "ts": "2030-01-01 10:00:00",
                              "summary": "复制槽 slot_a 的 catalog_xmin = 8123456789，平均 2.5 ms"})
GROUPED = EvidenceItem.from_dict({**ROW.to_dict(), "id": "E2", "summary": "语句 1234567 调用 42,310 次"})


def _material():
    ledger = EvidenceLedger(ledger_id="L", instance_key="k", env_summary="示例实例", items=(ROW, GROUPED),
                            eval_window={"begin": "2030-01-01 09:00:00", "end": "2030-01-01 11:00:00", "mode": "window"})
    return corrections.Material(ledger, None, "", "2030-01-01")


def test_grouped_numbers_match_the_plain_reading_both_ways():
    assert corrections._verbatim("复制槽 slot_a 的 catalog_xmin = 8,123,456,789", [ROW])
    assert corrections._verbatim("语句 1234567 调用 42310 次", [GROUPED])
    material = _material()
    text = "复制槽 slot_a 的 catalog_xmin = 8,123,456,789"
    assert material.fact("root_causes[0].title", text, [ROW]) == text and material.changes == []


def test_other_numbers_and_decimals_are_still_rejected():
    assert not corrections._verbatim("复制槽 slot_a 的 catalog_xmin = 8,123,456,780", [ROW])
    assert not corrections._verbatim("平均 25 ms", [ROW]) and corrections._verbatim("平均 2.5 ms", [ROW])
    material = _material()
    assert material.fact("root_causes[0].title", "复制槽 slot_a 的 catalog_xmin = 8,123,456,780", [ROW]) == ""
    assert [c.reason for c in material.changes] == ["所引来源未证实该表述"]
    assert corrections._plain_numbers("1,2 与 3,0004 与 12,345.67") == "1,2 与 3,0004 与 12345.67"
