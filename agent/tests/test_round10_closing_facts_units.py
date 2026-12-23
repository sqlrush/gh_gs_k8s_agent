"""到时收尾和写作素材共用的实测选择。"""
from dataclasses import replace

from common.evidence.ledger import EvidenceLedger, EvidenceItem
from common.evidence.renderer import render_degraded_inconclusive


def sample():
    row = EvidenceItem("E7", "record:gaussdb-vacuum", "复制槽 sync_a 的事务号跨度", metric="catalog_xmin 与当前事务号的差值",
                       value=5100000000, category="事务号跨度", objects=("复制槽 sync_a",), ts="12:31")
    return EvidenceLedger("L", "node", "", query_text="建表报错 Can't fit xid into page", items=(
        replace(row, id="E2", kind="inferred", value=87543), replace(row, id="E3", confirmed=False, value=78963),
        replace(row, id="E5", source="kb.doc", value=79903), row,
        replace(row, id="E8", value=245, objects=("复制槽 sync_b",), ts="12:32")))


def test_timeout_retains_measured_slot():
    text = render_degraded_inconclusive(sample(), reason="到时")
    assert all(s in text for s in ("sync_a", "catalog_xmin", "5100000000", "12:31", "下游"))
    assert not any(s in text for s in ("87543", "78963", "79903", "pg_drop_replication_slot", "目前取到的读数还指不出"))
    assert "当前还不能确定根因" in text


def test_byte_limit_and_non_disclosure():
    from common.evidence.closing_facts import select_facts
    ledger = sample()
    items = select_facts(ledger, primary=("复制槽 sync_b",))
    assert [r.id for r in items] == ["E8", "E7"]
    assert select_facts(ledger, byte_limit=9) == ()
    assert [r.id for r in select_facts(ledger, cited=("E7",), byte_limit=len(items[1].text.encode()))] == ["E7"]
    for raw in ("role: x\n影响", "SELECT * FROM test", "异常\x60名称", "10.0.0.2"):
        assert select_facts(replace(ledger, items=(replace(ledger.items[-1], objects=(raw,)),))) == ()
    other = replace(ledger.items[-1], source="record:gaussdb-health", metric="无关读数", objects=("无关",))
    assert not select_facts(replace(ledger, items=(other,)))


def test_slot_selection_for_different_query_and_new_names():
    ledger = sample()
    item = replace(ledger.items[-1], objects=("复制槽 consumer_4",))
    text = render_degraded_inconclusive(replace(ledger, items=(item,)))
    assert "consumer_4" in text and "sync_b" not in text
    assert "consumer_4" not in render_degraded_inconclusive(replace(ledger, items=(item,), query_text="网络延迟"))



def test_historical_join_shift_is_not_necessarily_a_live_generic_plan():
    from common.skillrecord import analyze_moment as am
    source = ("本次语句 id。已核对索引目录。非公开正文。本次语句的编号(unique_sql_id):7980。" + am.CHANGE_HEAD
              + "2031-03-02 01:00 那一小时起换了计划,变化前(2031-02-24 02:00)是 Hash Join,变化后是 Nested Loop"
                ";变化后计划里少估最严重的扫描节点:abc 估算 12 行、实际 299 行,少估 24.9 倍。")
    e = EvidenceItem("E1", "sqltune.plan", source, metric="observed_plan", objects=("acct.t",))
    ledger = replace(sample(), items=(e,), query_text="批处理查询超时怎么办")
    text = render_degraded_inconclusive(ledger)
    assert all(k in text for k in ("7980", "Hash Join", "Nested Loop", "12 行", "299 行", "2031-03-02"))
    assert "非公开" not in text and "已使用通用计划" not in text
    assert "7980" not in render_degraded_inconclusive(replace(ledger, items=(replace(e, source="kb.doc"),)))


def test_memory_holds_unit_and_session_without_exposing_arguments():
    m = EvidenceItem("E2", "record:gaussdb-memanalyze snapshot", "SQL=call demo.process('private')",
                     category="L3 会话", objects=("1234567.401",), metric="已用", value="4.99 GB")
    text = render_degraded_inconclusive(replace(sample(), items=(m,), query_text="动态内存为什么增长"))
    assert all(k in text for k in ("4.99 GB", "1234567.401", "demo.process", "复采"))
    assert "private" not in text and "确定泄漏" not in text
