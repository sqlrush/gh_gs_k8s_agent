"""平台探查:各种 MgmtResult 状态下的降级、事实摘要与时刻、记账(实测进台账,待核实不进)。"""
import time

import pytest

from common.evidence.ledger import EvidenceLedger
from common.inspect import factlog, platform_probe as pp
from common.inspect.facts import Fact
from common.mgmt import MgmtSession
from common.mgmt.result import MgmtResult

NOW = "2026-12-11 10:00:00"


class NoApiRunner:
    """直连路径的 runner:没有 run_api,管控接口一律「未开通」。"""
    def run(self, *_a, **_k):
        return []


def _ok(api, rows, fetched_at=NOW, note=""):
    return MgmtResult(api=api, status="ok", rows=tuple(rows), note=note, source="TPOPS 测试接口", fetched_at=fetched_at)


def _fail(api, status):
    return MgmtResult(api=api, status=status, note="原因：%s" % status, source="TPOPS 测试接口")


def _patch(monkeypatch, results):
    from common import mgmt
    for name, result in results.items():
        monkeypatch.setattr(mgmt, name, (lambda r: lambda s, start=None, end=None, **kw: r)(result))


def test_all_not_enabled_degrades_without_error():
    session = MgmtSession(NoApiRunner(), "10.0.0.1")
    result = pp.probe(session, time.monotonic() + 60)
    assert result.facts == () and len(result.failed) == len(pp.PROBES)
    assert all(o.status == "not_enabled" for o in result.failed)
    unchecked = [c for c in session.coverage() if not c.ok]
    assert unchecked and all(c.status == "not_enabled" for c in unchecked)
    assert result.lines() == []


def test_no_session_means_everything_unchecked():
    result = pp.probe(None, time.monotonic() + 60)
    assert result.facts == () and {o.probe for o in result.failed} == {p.name for p in pp.PROBES}


@pytest.mark.parametrize("status", ["not_enabled", "platform_error", "timeout", "bad_params", "no_instance"])
def test_each_failure_status_is_recorded_not_raised(monkeypatch, status):
    _patch(monkeypatch, {p.name: _fail("api.x.%s" % p.name, status) for p in pp.PROBES})
    result = pp.probe(object(), time.monotonic() + 60)
    assert result.facts == ()
    assert {o.status for o in result.failed} == {status}
    assert all(o.note for o in result.failed)


def test_adapter_exception_only_degrades_that_item(monkeypatch):
    from common import mgmt
    _patch(monkeypatch, {p.name: _ok("api.tpops.%s" % p.name, [{"instance_id": "i1"}]) for p in pp.PROBES})

    def boom(*_a, **_k):
        raise RuntimeError("bug")
    monkeypatch.setattr(mgmt, "hosts", boom)
    result = pp.probe(object(), time.monotonic() + 60)
    failed = {o.probe: o for o in result.failed}
    assert set(failed) == {"hosts"} and pp.ADAPTER_ERROR in failed["hosts"].note
    assert len(result.facts) == len(pp.PROBES) - 1


def test_deadline_skips_remaining_calls(monkeypatch):
    _patch(monkeypatch, {p.name: _ok("api.a.%s" % p.name, []) for p in pp.PROBES})
    result = pp.probe(object(), time.monotonic() + 1)        # 不够一次调用的余量
    assert result.facts == () and all(o.note == pp.SKIPPED_NOTE for o in result.failed)


def test_alarm_fact_summary_and_event_time(monkeypatch):
    rows = [{"alarm_name": "CPU 使用率超阈值", "severity": "major", "active": True, "status": "activated",
             "first_alarm_time": "2026-12-11 09:31:00", "last_alarm_time": "2026-12-11 09:58:00"},
            {"alarm_name": "连接数高", "severity": "minor", "active": False, "status": "cleared",
             "first_alarm_time": "2026-12-11 08:00:00", "last_alarm_time": "2026-12-11 08:10:00"}]
    _patch(monkeypatch, {"alarms": _ok("api.tpops.alarm.records", rows)})
    result = pp.probe(object(), time.monotonic() + 60, probes=(pp.Probe("alarms", "phenomenon"),))
    fact = result.facts[0]
    assert fact.source == "api:api.tpops.alarm.records" and fact.slot == "phenomenon"
    assert "告警 2 条" in fact.summary and "仍激活 1 条" in fact.summary and "CPU 使用率超阈值" in fact.summary
    assert fact.at == "2026-12-11 09:58:00"                    # 事件时刻,不是取数时刻
    assert fact.values["count"] == 2


def test_empty_ok_result_is_a_measured_fact(monkeypatch):
    _patch(monkeypatch, {"alarms": _ok("api.tpops.alarm.records", [])})
    fact = pp.probe(object(), time.monotonic() + 60, probes=(pp.Probe("alarms", "phenomenon"),)).facts[0]
    assert "没有告警" in fact.summary and fact.at == "" and fact.values["fetched_at"] == NOW   # 空结果不记时刻


def test_generic_summary_for_supplement_probes(monkeypatch):
    # 变化槽三项有专门的摘要写法(见 test_inspect_change_probe_units);范围槽的平台 TopSql 走通用写法
    _patch(monkeypatch, {"top_sql": _ok("api.tpops.topsql.list", [{"unique_sql_id": "3058812746", "calls": 37863,
                                                                   "time": "2026-12-11 09:20:00"}])})
    probes = pp.SUPPLEMENTS["scope"][:1]
    fact = pp.probe(object(), time.monotonic() + 60, probes=probes).facts[0]
    assert fact.slot == "scope" and "取到 1 条" in fact.summary and "3058812746" in fact.summary


def _ledger():
    return EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="e")


def test_facts_go_into_ledger_once_and_claims_stay_out():
    measured = Fact("api:api.tpops.alarm.records", "告警 1 条", "phenomenon", NOW, {"rows": [{"a": "x" * 9000}]})
    claimed = Fact("api:api.tpops.alarm.records", "告警说 CPU 92%", "phenomenon", claimed=True)
    ledger, ids = factlog.record(_ledger(), [measured, claimed, measured])
    assert ids == ("E1",) and len(ledger.items) == 1
    item = ledger.items[0]
    assert (item.kind, item.confirmed, item.category, item.metric, item.ts) == (
        "measured", True, "inspect", "phenomenon", NOW)
    assert item.value.get("truncated") is True                 # 超长原始行不进台账
    again, more = factlog.record(ledger, [measured])
    assert more == () and again is ledger
    assert factlog.source_kind(item) == "api" and factlog.kinds_of(ledger.items) == ("api",)


def _fake_session(**kw):
    import mgmt_fake
    return mgmt_fake, mgmt_fake.session({}, **kw)


def test_real_adapters_with_registry_checked_fake_runner():
    mf, session = _fake_session()
    probes = pp.PROBES + tuple(p for group in pp.SUPPLEMENTS.values() for p in group)
    result = pp.probe(session, time.monotonic() + 60, probes, start="2026-12-11 09:00:00", end="2026-12-11 10:00:00")
    assert result.failed == () and len(result.facts) == len(probes)
    by_api = {f.values["api"]: f for f in result.facts}
    alarm = by_api[mf.apis.T_ALARMS]
    assert "节点故障" in alarm.summary and alarm.at == "2026-12-11 09:44:00" and alarm.slot == "phenomenon"
    assert by_api[mf.apis.G_INSTANCES].at == ""                     # 此刻快照不记事件时刻
    assert "82.05%" in by_api[mf.apis.G_VOLUME].summary
    assert all(line.split("：", 1)[0] for line in result.lines())   # 每行带人话来源
    assert not [c for c in session.coverage() if not c.ok]


def test_partly_enabled_platform_degrades_per_item():
    mf, session = _fake_session(enabled=[mf_api for mf_api in ("api.tpops.alarm.counts",)])
    result = pp.probe(session, time.monotonic() + 60)
    assert [f.values["api"] for f in result.facts] == ["api.tpops.alarm.counts"]
    statuses = {o.probe: o.status for o in result.failed}
    assert statuses["hosts"] == "not_enabled" and statuses["alarms"] in ("not_enabled", "no_instance")
    lines = [c.line() for c in session.coverage() if not c.ok]
    assert lines and all(line for line in lines)


def test_missing_numbers_are_said_plainly(monkeypatch):
    _patch(monkeypatch, {"storage_usage": _ok("api.gaussdb.instance.volume_usage",
                                              [{"used_gb": 0, "total_gb": 0, "used_pct": None}]),
                         "hosts": _ok("api.tpops.host.list", [{"host_name": "h1", "status": "使用中"}])})
    probes = (pp.Probe("storage_usage", "phenomenon"), pp.Probe("hosts", "object"))
    storage, hosts = pp.probe(object(), time.monotonic() + 60, probes=probes).facts
    assert "使用率平台没给" in storage.summary and "None" not in storage.summary
    assert "h1 状态 使用中" in hosts.summary and "未给 核" not in hosts.summary


@pytest.mark.parametrize("row,expected", [
    ({"task_id": "t1", "created_at": "2026-12-11 09:00:00", "ended_at": "2026-12-11 09:20:00"}, "2026-12-11 09:20:00"),
    ({"sql_id": "q1", "start_time": "2026-12-11 08:00:00", "finish_time": "2026-12-11 08:05:00"}, "2026-12-11 08:05:00"),
    ({"backup_id": "b1", "begin_time": "2026-12-11 01:00:00", "end_time": "2026-12-11 01:40:00"}, "2026-12-11 01:40:00"),
])
def test_event_time_reads_end_fields(row, expected):
    fact = pp.fact_of(pp.Probe("tasks", pp.SLOT_CHANGE), _ok("api.x", [row]))
    assert fact.at == expected and fact.values["fetched_at"] == NOW
