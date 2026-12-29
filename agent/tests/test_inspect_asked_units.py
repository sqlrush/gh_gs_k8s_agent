"""触发原文点名的指标(common/inspect/asked.py):认得出、取得到、写得清。

钉住:
  - 一句话里点名的 CPU / 内存 / 锁等待都认出来,按说到的先后;结构化告警已经核实的那一项不重复取;
  - 所问时段有平台曲线时给时段内的最高值(TPS 这类过低才算异常的给最低值)和时刻,时段外的峰值不算;
  - 只有库内此刻值时如实写「此刻」,所问时段没取到要说出来,不拿此刻值冒充;
  - 两边都没取到的指标列进 missing。
"""
import itertools

import pytest

from common.inspect import alert_platform, alert_probe, asked, rounds, trigger
from common.mgmt.result import MgmtResult

NOW = "2026-12-11 11:00:00"
BEGIN, END = "2026-12-11 10:05:00", "2026-12-11 10:25:00"
METRICS_API = "api.tpops.monitor.metrics"


class Runner:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def run(self, name, _values=None):
        self.calls.append(name)
        got = self.rows.get(name, [])
        return got[min(self.calls.count(name) - 1, len(got) - 1)] if got and isinstance(got[0], list) else got


def _os(busy, idle):
    return [{"name": "BUSY_TIME", "value": str(busy)}, {"name": "IDLE_TIME", "value": str(idle)},
            {"name": "IOWAIT_TIME", "value": "0"}, {"name": "NUM_CPUS", "value": "8"}]


ROWS = {alert_probe.OS_RUNTIME: [_os(1000, 9000), _os(1035, 9065)],
        alert_probe.LIVE_COUNTERS: [{"item": "cpu_time_us", "value": "1"}],
        alert_probe.MEMORY: [{"memorytype": "max_dynamic_memory", "memorymbytes": "10000"},
                             {"memorytype": "dynamic_used_memory", "memorymbytes": "6100"}],
        alert_probe.LOCK_CHAIN: [{"sessionid": "11"}, {"sessionid": "12"}, {"sessionid": "12"}]}


def _points(metric, values, node="dn_6001"):
    return [{"metric": metric, "node_id": node, "node_role": "primary", "dimension": None, "interval_s": 60.0,
             "time": "2026-12-11 %s:00" % hm, "value": v} for hm, v in values]


@pytest.fixture
def platform(monkeypatch):
    state = {"rows": [], "status": "ok", "calls": [], "units": {}}

    def series(_s, start, end, *, metrics=(), **_k):
        state["calls"].append((start, end, tuple(metrics)))
        return MgmtResult(METRICS_API, state["status"], tuple(state["rows"]))
    monkeypatch.setattr(alert_platform, "metric_series", series)
    monkeypatch.setattr(asked.metric_units, "platform_units", lambda _s: state["units"])
    return state


def _check(names, rows=None, mgmt=object(), begin=BEGIN, end=END):
    ticks = itertools.count(0.0, 3.0)
    return asked.check(asked.named(names), Runner(ROWS if rows is None else rows), mgmt, NOW, begin, end,
                       sleep=lambda _s: None, clock=lambda: next(ticks))


@pytest.mark.parametrize("text,keys", [
    ("10.1.2.3 的 orderdb 库 10:15 左右 CPU、内存、锁等待异常，请巡检", ["db_cpu", "memory", "lock_wait"]),
    ("主机CPU使用率过高", ["host_cpu"]),
    ("上午交易有点卡，怀疑账户表 t_account 被锁了", ["lock_wait"]),
    ("14:30 TPS 掉到 12，活跃会话堆积", ["tps", "active_sessions"]),
    ("参数变更后例行巡检", []),
    ("核对 coredb 里 trade.t_order 的全部索引合计占用是否超过 8,000,000,000 字节", []),
    ("检查复制槽保留日志的风险", []),
    ("", []),
])
def test_named_metrics_follow_the_order_they_were_said(text, keys):
    assert [m.key for m in asked.named(text)] == keys


def test_metric_already_verified_by_the_alert_is_not_taken_twice():
    alert = {"name": "主机 CPU 使用率过高", "metric": "host_cpu_usage"}
    assert [m.key for m in asked.named("CPU 高，同时有锁等待", alert)] == ["lock_wait"]


def test_window_peak_comes_from_the_asked_window_only(platform):
    platform["rows"] = _points("sys001_cpu_usage", [("09:40", 97.0), ("10:06", 40.0), ("10:15", 93.4), ("10:25", 50.0)])
    got = _check("10:15 CPU 高")
    curve = next(f for f in got.facts if f.source == "api:" + METRICS_API)
    assert curve.values["peak"] == 93.4 and curve.values["peak_at"] == "2026-12-11 10:15:00"
    assert "最高 93.4%" in curve.summary and "此前约 97%" in curve.summary
    assert curve.at == "2026-12-11 10:15:00" and curve.values["role"] == asked.ROLE


def test_all_named_metrics_share_one_platform_call(platform):
    platform["rows"] = (_points("sys001_cpu_usage", [("10:15", 93.4)])
                        + _points("rds111_process_used_memory_usage", [("10:12", 71.0)])
                        + _points("rds195_gaussv5_locks_session", [("10:11", 3.0)]))
    got = _check("CPU、内存、锁等待异常")
    assert len(platform["calls"]) == 1 and got.missing == ()
    assert asked.phrase([f.values for f in got.facts]) == "10:05–10:25 最高 CPU 93.4%、内存 71%、等锁会话 3 个"


def test_lowest_value_answers_a_low_direction_metric(platform):
    platform["rows"] = _points("rds400_gaussv5_total_counter", [("10:08", 510.0), ("10:16", 12.0)])
    got = _check("TPS 掉了", rows={})
    assert "TPS 最低 12" in asked.phrase([f.values for f in got.facts])


def test_highest_node_answers_when_several_nodes_report(platform):
    platform["rows"] = (_points("sys001_cpu_usage", [("10:15", 30.0), ("10:25", 29.0)], node="dn_6002")
                        + _points("sys001_cpu_usage", [("10:15", 93.4), ("10:25", 20.0)]))
    curve = next(f for f in _check("CPU 高").facts if f.source.startswith("api:"))
    assert curve.values["peak"] == 93.4 and curve.values["node"] == "dn_6001"


def test_only_current_value_is_never_passed_off_as_the_asked_moment(platform):
    platform["status"] = "error"
    got = _check("10:15 内存高")
    text = asked.phrase([f.values for f in got.facts])
    assert text == "内存此刻 61%，所问时段曲线未取到"


def test_without_a_window_the_current_value_is_the_answer(platform):
    got = _check("内存高、有锁等待", begin="", end="")
    assert asked.phrase([f.values for f in got.facts]) == "此刻内存 61%、等锁会话 2 个"


def test_metric_with_no_reading_at_all_is_reported_missing(platform):
    platform["status"] = "error"
    got = _check("CPU、内存异常", rows={alert_probe.MEMORY: ROWS[alert_probe.MEMORY]})
    assert got.missing == ("CPU",)


def test_no_platform_session_still_answers_from_the_database():
    got = _check("内存高", mgmt=None, begin="", end="")
    assert got.missing == () and asked.phrase([f.values for f in got.facts]) == "此刻内存 61%"


def test_date_is_written_when_the_asked_window_is_not_today(platform):
    platform["rows"] = [{**p, "time": p["time"].replace("12-11", "12-10")}
                        for p in _points("sys001_cpu_usage", [("10:15", 93.4)])]
    got = _check("CPU 高", begin="2026-12-10 10:05:00", end="2026-12-10 10:25:00")
    assert asked.phrase([f.values for f in got.facts]).startswith("12-10 10:05–10:25 最高 CPU 93.4%")


def test_round_one_takes_the_named_metrics_and_records_what_is_missing(monkeypatch):
    seen = {}

    def fake(metrics, runner, mgmt, now, begin, end):
        seen.update(keys=[m.key for m in metrics], window=(begin, end))
        return asked.Checked((), ("内存",))
    monkeypatch.setattr(asked, "check", fake)
    monkeypatch.setattr(rounds, "_triage", lambda _i, closed=False: object())
    monkeypatch.setattr(rounds, "_probe", lambda _i, _d: rounds.platform_probe.ProbeResult())
    trig = trigger.parse("10.1.2.3 的 orderdb 库 CPU、内存异常", ())
    one = rounds.round_one(rounds.Inputs(trigger=trig, level="L1", runner=None, instance_key="k", env_profile=None,
                                         handle="h", begin=BEGIN, end=END), 30.0)
    assert seen == {"keys": ["db_cpu", "memory"], "window": (BEGIN, END)}
    assert one.asked.missing == ("内存",)
    assert [f for f in one.failures if f.startswith(rounds.ASKED_NAME)] == ["点名指标：内存没有取到读数"]


def test_response_time_curve_is_not_called_slow_sql(platform):
    platform["rows"] = _points("rds104_gaussv5_P95", [("10:15", 850000.0)])
    platform["units"] = {"rds104_gaussv5_P95": "us"}
    said = asked.phrase([f.values for f in _check("慢 SQL 增多", rows={}).facts])
    assert said == "10:05–10:25 最高 P95 响应时间 850 毫秒"


def test_time_units_are_written_for_people():
    assert asked.show(850000, "us") == "850 毫秒" and asked.show(12500000, "us") == "12.5 秒"
    assert asked.show(320, "ms") == "320 毫秒" and asked.show(900, "us") == "0.9 毫秒"


def test_read_write_splitting_does_not_name_iops():
    assert [m.key for m in asked.named("读写分离节点异常")] == []
    assert [m.key for m in asked.named("读写分离节点 IOPS 高")] == ["io"]
