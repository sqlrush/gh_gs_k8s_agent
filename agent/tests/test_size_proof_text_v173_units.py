"""量级证明认字符串读数(v1.7.3)。

曾经:grounding._size_proof 只认数字型 value 或摘要里的「数字+单位」;发现类条目的读数按字符串记账
(「1,234,567」「1.5e9」),跨度这类没有单位的大数因此证明不了量级。
现在:value 整体是一个数(含千分位、科学计数)时按数字认;会话号、对象号这类标识列照旧不算;解析不了的照旧看摘要。
名称、数字都是合成输入。
"""
import pytest

from common.evidence import grounding
from common.evidence.ledger import EvidenceItem


def _item(value, metric="跨度", summary="发现：某对象的跨度"):
    return EvidenceItem("E1", "triage.finding", summary, category="x", metric=metric, value=value)


@pytest.mark.parametrize("value", ["1,234,567", "1.5e9", " 42 ", "3.25", 7, 0.5])
def test_numeric_text_and_numbers_prove_size(value):
    assert grounding._size_proof(_item(value))


@pytest.mark.parametrize("value", ["0", "-12", "abc", "12 abc", "1,23", "", None, 0])
def test_non_positive_or_non_numeric_text_does_not(value):
    assert not grounding._size_proof(_item(value))


def test_identity_metrics_are_not_magnitudes_even_as_text():
    assert not grounding._size_proof(_item("12345", metric="pid"))
    assert not grounding._size_proof(_item("12345", metric="rel_oid"))


def test_unparsed_text_still_falls_back_to_amounts_in_the_summary():
    assert grounding._size_proof(_item("见摘要", summary="发现：表大小 12 GB"))
