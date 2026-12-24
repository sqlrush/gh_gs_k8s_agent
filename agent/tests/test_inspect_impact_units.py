from dataclasses import replace
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.inspect import closing, impact


def example():
    t = "2026-10-11 05:12:30"
    source = "record:gaussdb-health"
    items = (
        EvidenceItem("E2", source, "", metric="同步提交无可用同步备", ts=t,
                     value="synchronous_commit=on、standby_names=remote_5，但当前 0 个 sync 备库"),
        EvidenceItem("E5", source, "", metric="活跃集中在单条 SQL", value="75% (45/60) 在: COMMIT", ts=t),
        EvidenceItem("E6", "api:api.tpops.alarm.records", "", ts=t, value={"rows": [
            {"alarm_name": "节点故障", "active": True, "description": "节点 remote_5 故障"}]}))
    return EvidenceLedger("l", "demo", "", items=items, inspect={"level": "L2"})


def test_impact_is_independent_of_cause():
    ledger = example()
    decision = closing.decide(ledger, None, {"alert_verdict": "confirmed"})
    assert decision.top == "P0" and decision.confidence == "inconclusive"
    assert decision.graded[0].evidence_ids == ("E2", "E5", "E6") and "45" in decision.graded[0].title
    assert "RPO" in decision.human[0] and "审批" in decision.human[0]
    assert "已确认当前影响" in closing.status_block(closing.status_of({"session": {"id": "ses_demo"}}, decision), decision.human, decision.graded)
    assert not impact.current(ledger, "recovered")
    assert not impact.current(replace(ledger, inspect=None), "confirmed")


def test_do_not_upgrade_stale_or_unrelated_data():
    ledger = example()
    sync, hot, alarm = ledger.items
    for items in ((sync, hot), (sync, alarm), (hot, alarm),
                  (sync, hot, replace(alarm, ts="2024-10-11 05:12:30")),
                  (sync, hot, replace(alarm, ts="invalid")),
                  (sync, hot, replace(alarm, value={"rows": []})),
                  (sync, replace(hot, value="90% (1/300) 在: COMMIT"), alarm),
                  (sync, replace(hot, value="75% (45/60) 在: SELECT"), alarm),
                  (sync, hot, replace(alarm, confirmed=False)),
                  (sync, hot, alarm, replace(hot, ts="2026-10-11 05:13:00", metric="概况", value="Sync")),
                  (replace(sync, value=sync.value.replace("remote_5", "remote_50")), hot, alarm)):
        assert impact.current(replace(ledger, items=items), "confirmed") is None
