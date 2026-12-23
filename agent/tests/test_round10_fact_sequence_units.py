from dataclasses import replace

from test_evidence_inspect_alert_material_units import _ledger, _item, _judgment


def test_incident_preserves_host_time_and_scope():
    from common.inspect.fact_sequence import timeline_facts
    samples = (_item("E7", "api:api.tpops.alarm.records", "节点故障，首次 2030-01-03 09:40:00", 1),
               _item("E8", "record:gaussdb-health", "同步提交等待 39 个", 39, ts="2030-01-03 09:50:30"),
               _item("E9", "record:gaussdb-health", "synchronous_commit=off", "off", ts="2030-01-03 09:49:20"),
               _item("E10", "kb.doc", "历史主机故障，TPS=34788", 34788))
    ledger = replace(_ledger(), items=samples)
    result = timeline_facts(ledger, _judgment(), visible={"E7", "E8", "E9", "E10"})
    assert [i.id for i in result] == ["E7", "E9", "E8"]
    text = "".join(i.text for i in result)
    assert "首次" in text and "09:40:00" in text and "off" in text and "平台" in text and "库内" in text
    assert "34788" not in text and "主因" not in text and "常态" not in text
    assert not timeline_facts(ledger, _judgment(), visible=set())
    assert not timeline_facts(replace(ledger, inspect={}), _judgment())


def test_visible_account_units_and_plan_gaps():
    from common.inspect.fact_sequence import timeline_facts
    from common.evidence.inspect_writing import focus_lines
    samples = (_item("E1", "triage.lock_chain", "根会话 9321 账号 bill_user 申请锁", 1),
               _item("E2", "api:api.gaussdb.config.change_history", "work_mem 模板 12MB", 12),
               _item("E3", "record:gaussdb-wdr collect", "排序落盘 145 MiB", 145),
               _item("E4", "triage.plan_shift", "计划变化 估算行数 28", 28),
               replace(_item("E5", "record:gaussdb-health", "落盘 346 MB", 346), confirmed=False))
    ledger = replace(_ledger(), items=samples)
    text = "".join(i.text for i in timeline_facts(ledger, _judgment(), visible={i.id for i in samples}))
    assert all(k in text for k in ("bill_user", "12MB", "145 MiB", "估算行数"))
    assert all(k not in text for k in ("346", "GiB", "实际行数", "已过期"))
    assert "ANALYZE" in "".join(focus_lines(ledger, {"E4"}))
    assert "ANALYZE" not in "".join(focus_lines(ledger, {"E1"}))
    assert not timeline_facts(ledger, _judgment(), visible={"E2"}, byte_limit=4)
