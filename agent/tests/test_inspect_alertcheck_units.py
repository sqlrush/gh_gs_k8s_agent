"""告警核实(v1.7.0 巡检,common/inspect/alertcheck.py)。四种结论各至少两例,含平台侧未开通。

钉住:
  confirmed        此刻库内口径仍越线(活跃会话过高、TPS 低于下限、平台未开通时的内存);
  recovered        此刻没越线,平台曲线峰值或告警记录证明期间越过(CPU 冲高已结束、告警已清除);
  not_reproduced   此刻没越线、也找不到越过的记录;平台未开通时只说到「此刻没越线」;
  metric_mismatch  主机 CPU 高而库内 CPU 低(两侧数字并列);平台此刻越线而库内没有;
平台侧没取到时 basis 开头写明「只按库内口径判」,不因为平台没数就判口径不一致;累计量取两次采样的增量。
"""
import itertools

import pytest

from common.inspect import alert_metrics as am
from common.inspect import alert_platform, alert_probe, alertcheck
from common.inspect import facts as F
from common.mgmt.result import MgmtResult

NOW = "2026-12-11 10:00:00"
ALARMS_API = "api.tpops.alarm.records"
METRICS_API = "api.tpops.monitor.metrics"


def _os(busy, idle, iowait=0, cpus=8):
    return [{"name": "BUSY_TIME", "value": str(busy)}, {"name": "IDLE_TIME", "value": str(idle)},
            {"name": "IOWAIT_TIME", "value": str(iowait)}, {"name": "NUM_CPUS", "value": str(cpus)}]


def _live(cpu_us=1_000_000, commit=100, rollback=0, deadlocks=0):
    return [{"item": "now", "value": NOW}, {"item": "cpu_time_us", "value": str(cpu_us)},
            {"item": "xact_commit", "value": str(commit)}, {"item": "xact_rollback", "value": str(rollback)},
            {"item": "deadlocks", "value": str(deadlocks)}]


class Runner:
    """按脚本名回结果;给的是若干次结果的列表(list of list)时按调用次序依次返回。"""

    def __init__(self, rows):
        self.rows, self.calls = dict(rows), []

    def run(self, name, _values=None):
        self.calls.append(name)
        value = self.rows.get(name, [])
        if value and isinstance(value[0], list):
            return value[min(self.calls.count(name) - 1, len(value) - 1)]
        return value


def _host(busy_pct, db_pct, cpus=8, gap=3.0):
    """两次采样:主机忙时间占比 busy_pct,库内 CPU 时间占全部核 db_pct。"""
    return {alert_probe.OS_RUNTIME: [_os(1000, 9000, cpus=cpus), _os(1000 + busy_pct, 9000 + 100 - busy_pct, cpus=cpus)],
            alert_probe.LIVE_COUNTERS: [_live(), _live(cpu_us=1_000_000 + db_pct / 100 * gap * 1e6 * cpus)]}


def _curve(values, metric="sys001_cpu_usage", node="dn_6001", start_min=0):
    return tuple({"metric": metric, "node_id": node, "node_role": "primary", "interval_s": 60.0, "dimension": None,
                  "time": "2026-12-11 %02d:%02d:00" % divmod(9 * 60 + start_min + i, 60), "value": v}
                 for i, v in enumerate(values))


def _alarm(name, active, first="2026-12-11 09:12:00", last="2026-12-11 09:29:00", alarm_id="ALM-1"):
    return {"alarm_id": alarm_id, "alarm_name": name, "severity": "major", "status": "activated" if active else "cleared",
            "active": active, "instance_id": "i-1", "node_id": "dn_6001", "first_alarm_time": first,
            "last_alarm_time": last, "description": ""}


@pytest.fixture
def platform(monkeypatch):
    state = {"alarms": MgmtResult(ALARMS_API, "ok", ()), "curve": MgmtResult(METRICS_API, "ok", ()), "asked": []}
    monkeypatch.setattr(alert_platform, "alarms", lambda _s, start, end, **_k: state["alarms"])

    def series(_s, start, end, *, metrics=(), **_k):
        state["asked"].append((start, end, tuple(metrics)))
        return state["curve"]
    monkeypatch.setattr(alert_platform, "metric_series", series)
    return state


def _verify(alert, rows, mgmt=object()):
    ticks = itertools.count(0.0, 3.0)
    return alertcheck.verify_alert(alert, Runner(rows), mgmt, NOW, sleep=lambda _s: None, clock=lambda: next(ticks))


# ---------------------------------------------------------------- confirmed

def test_active_sessions_still_high_is_confirmed_with_alarm_record(platform):
    platform["alarms"] = MgmtResult(ALARMS_API, "ok", (_alarm("数据库活跃会话数过高", True, alarm_id="ALM-30017"),))
    alert = {"name": "数据库活跃会话数过高", "metric": "active_sessions", "value": "168", "threshold": "100",
             "starts_at": "2026-12-11 09:50:00", "ref": "ALM-30017"}
    got = _verify(alert, {alert_probe.CONN_STATES: [{"state": "active", "cnt": "165"}, {"state": "idle", "cnt": "40"}]})
    assert got.verdict == alertcheck.CONFIRMED
    assert got.db_value == "库内此刻活跃会话 165 个" and got.threshold == "100"
    assert got.alarm_record["alarm_id"] == "ALM-30017"
    assert "平台告警记录首次 2026-12-11 09:12:00、仍激活" in got.basis
    assert {f.source for f in got.facts} >= {"sql:health.conn_states", "api:" + ALARMS_API}


def test_tps_below_floor_is_confirmed_by_commit_delta(platform):
    alert = {"name": "TPS 低于下限", "metric": "tps", "value": "12", "threshold": "500"}
    rows = {alert_probe.OS_RUNTIME: [_os(1, 1), _os(2, 2)],
            alert_probe.LIVE_COUNTERS: [_live(commit=1000), _live(commit=1030)]}
    got = _verify(alert, rows)
    assert got.verdict == alertcheck.CONFIRMED
    assert "每秒事务数" in got.db_value and "10.0 个" in got.db_value


def test_memory_confirmed_with_platform_off(platform):
    alert = {"name": "内存使用率过高", "value": "92%", "threshold": "85%"}
    rows = {alert_probe.MEMORY: [{"memorytype": "max_dynamic_memory", "memorymbytes": "10000"},
                                 {"memorytype": "dynamic_used_memory", "memorymbytes": "9200"}]}
    got = _verify(alert, rows, mgmt=None)
    assert got.verdict == alertcheck.CONFIRMED
    assert got.basis.startswith(alertcheck.PLATFORM_OFF) and got.platform_value == "平台侧未开通"


# ---------------------------------------------------------------- recovered

def test_cpu_spike_already_over_is_recovered(platform):
    platform["curve"] = MgmtResult(METRICS_API, "ok", _curve([30] * 10 + [93] * 19 + [28] * 30))
    platform["alarms"] = MgmtResult(ALARMS_API, "ok", (_alarm("CPU使用率过高", False),))
    alert = {"name": "CPU 使用率过高", "value": "93%", "threshold": "85%", "starts_at": "2026-12-11 09:10:00"}
    got = _verify(alert, _host(28, 20))
    assert got.verdict == alertcheck.RECOVERED
    assert "主机 CPU 使用率(操作系统口径)28.0%" in got.db_value
    assert "期间峰值 93%(2026-12-11 09:10:00)" in got.basis and "最后一次越线在 2026-12-11 09:28:00" in got.basis
    assert "此刻已回到阈值 85% 以内" in got.basis                         # 平台读数与阈值都带单位
    assert "已清除" in got.basis
    assert platform["asked"][0][:2] == ("2026-12-11 08:40:00", NOW)          # 告警开始前 30 分钟起
    assert "告警前基线约 30%" in got.platform_value and "此刻 28%(" in got.platform_value


def test_cleared_alarm_without_curve_is_recovered(platform):
    platform["alarms"] = MgmtResult(ALARMS_API, "ok", (_alarm("数据库活跃会话数过高", False),))
    platform["curve"] = MgmtResult(METRICS_API, "not_enabled", note="本环境未开通")
    alert = {"name": "数据库活跃会话数过高", "metric": "active_sessions", "value": "130", "threshold": "100"}
    got = _verify(alert, {alert_probe.CONN_STATES: [{"state": "active", "cnt": "20"}]})
    assert got.verdict == alertcheck.RECOVERED
    assert "此刻已回到阈值 100 以内" in got.basis and "平台告警记录:首次" in got.basis


# ---------------------------------------------------------------- not_reproduced

def test_no_breach_and_no_record_is_not_reproduced(platform):
    platform["curve"] = MgmtResult(METRICS_API, "ok", _curve([10] * 40, metric="rds117_gaussv5_active_session"))
    alert = {"name": "数据库活跃会话数过高", "metric": "active_sessions", "value": "130", "threshold": "100"}
    got = _verify(alert, {alert_probe.CONN_STATES: [{"state": "active", "cnt": "10"}]})
    assert got.verdict == alertcheck.NOT_REPRODUCED
    assert "平台告警记录与监控曲线里也没有越过的时段" in got.basis and got.alarm_record is None


def test_platform_off_only_says_not_breaching_now(platform):
    alert = {"name": "数据库活跃会话数过高", "metric": "active_sessions", "value": "130", "threshold": "100"}
    got = _verify(alert, {alert_probe.CONN_STATES: [{"state": "active", "cnt": "10"}]}, mgmt=None)
    assert got.verdict == alertcheck.NOT_REPRODUCED
    assert got.basis.startswith(alertcheck.PLATFORM_OFF) and "无从回看" in got.basis
    assert platform["asked"] == []


def test_unrecognised_alert_without_platform_is_not_reproduced(platform):
    got = _verify({"name": "ALM-88231 实例异常"}, {}, mgmt=None)
    assert got.verdict == alertcheck.NOT_REPRODUCED
    assert got.db_value == "告警指标认不出,没法对照库内口径" and got.metric == "ALM-88231 实例异常"


# ---------------------------------------------------------------- metric_mismatch

def test_host_cpu_high_but_db_cpu_low_is_metric_mismatch(platform):
    platform["curve"] = MgmtResult(METRICS_API, "ok", _curve([40] * 40 + [96] * 20))
    alert = {"name": "主机 CPU 使用率过高", "metric": "host_cpu_usage", "value": "96%", "threshold": "90%",
             "node": "dn_6001", "starts_at": "2026-12-11 09:42:00"}
    got = _verify(alert, _host(96, 20))
    assert got.verdict == alertcheck.METRIC_MISMATCH
    assert "主机 CPU 使用率(操作系统口径)96.0%" in got.db_value and "库内 CPU(时间模型 CPU_TIME 增量占 8 核)20.0%" in got.db_value
    assert "sys001_cpu_usage 节点 dn_6001 此刻 96%(" in got.platform_value and "期间峰值 96%(" in got.platform_value
    assert "此刻 96%越过阈值" in got.basis and "远低于阈值 90%" in got.basis
    assert "不是数据库业务造成的" in got.basis
    assert any(f.source == "sql:health.live_counters" for f in got.facts)


def test_platform_breaching_while_db_is_quiet_is_metric_mismatch(platform):
    platform["curve"] = MgmtResult(METRICS_API, "ok", _curve([160] * 20, metric="rds117_gaussv5_active_session"))
    alert = {"name": "数据库活跃会话数过高", "metric": "active_sessions", "value": "160", "threshold": "100"}
    got = _verify(alert, {alert_probe.CONN_STATES: [{"state": "active", "cnt": "12"}]})
    assert got.verdict == alertcheck.METRIC_MISMATCH
    assert "平台此刻 160个 越过阈值 100,库内此刻没有" in got.basis


def test_platform_missing_is_never_turned_into_mismatch(platform):
    platform["alarms"] = MgmtResult(ALARMS_API, "platform_error", note="平台报错:HTTP 500")
    platform["curve"] = MgmtResult(METRICS_API, "timeout", note="调用超时")
    alert = {"name": "数据库活跃会话数过高", "metric": "active_sessions", "value": "160", "threshold": "100"}
    got = _verify(alert, {alert_probe.CONN_STATES: [{"state": "active", "cnt": "12"}]})
    assert got.verdict == alertcheck.NOT_REPRODUCED
    assert got.basis.startswith("平台侧没取到(") and "只按库内口径判" in got.basis


# ---------------------------------------------------------------- 口径与输入

def test_counters_going_backwards_are_not_subtracted():
    rows = {alert_probe.OS_RUNTIME: [_os(5000, 5000), _os(100, 100)],
            alert_probe.LIVE_COUNTERS: [_live(commit=900), _live(commit=10)]}
    ticks = itertools.count(0.0, 3.0)
    got = alert_probe.take(Runner(rows), [am.PROBE_HOST_CPU, am.PROBE_TPS], NOW, sleep=lambda _s: None,
                           clock=lambda: next(ticks))
    assert not got[am.PROBE_HOST_CPU].ok and not got[am.PROBE_TPS].ok
    assert "倒退" in got[am.PROBE_TPS].note


def test_connection_ratio_threshold_compares_the_ratio(platform):
    alert = {"name": "连接使用率过高", "metric": "conn_usage", "value": "85%", "threshold": "80%"}
    got = _verify(alert, {alert_probe.OVERVIEW: [{"numbackends": "900", "max_conn": "1000"}]}, mgmt=None)
    assert got.verdict == alertcheck.CONFIRMED and "占 90.0%" in got.db_value


def test_alert_metric_table_matches_codes_and_names():
    assert am.match({"metric": "host_cpu_usage"}).key == "host_cpu"
    assert am.match({"name": "主机CPU使用率过高"}).key == "host_cpu"
    assert am.match({"name": "CPU使用率过高"}).key == "db_cpu"
    assert am.match({"name": "TPS 低于下限", "metric": "tps"}).key == "tps"
    assert am.direction_of({"name": "TPS 低于下限"}, am.BY_KEY["tps"]) == am.LOW
    assert am.match({"name": "ALM-88231 实例异常"}) is None


@pytest.mark.parametrize("alert, now, exc", [
    ({}, NOW, TypeError), (["x"], NOW, TypeError), ({"name": "CPU 过高"}, "10:00", ValueError),
])
def test_bad_inputs_fail_fast(alert, now, exc):
    with pytest.raises(exc):
        alertcheck.verify_alert(alert, Runner({}), None, now)


def test_unregistered_probe_key_is_a_bug():
    with pytest.raises(ValueError):
        alert_probe.take(Runner({}), ["disk_free"], NOW)


def test_verdicts_are_the_status_json_values():
    from common.inspect import status
    assert set(alertcheck.VERDICTS) < set(status.VERDICTS)


def test_every_fact_is_a_valid_ledger_fact(platform):
    platform["alarms"] = MgmtResult(ALARMS_API, "ok", (_alarm("主机CPU使用率过高", True),))
    platform["curve"] = MgmtResult(METRICS_API, "ok", _curve([96] * 20))
    got = _verify({"name": "主机CPU使用率过高", "value": "96", "threshold": "90"}, _host(96, 20))
    assert len(got.facts) == 4
    assert all(isinstance(f, F.Fact) and f.slot in F.SLOTS and not f.claimed for f in got.facts)


# ---- 平台曲线按数据 IP 归节点(common/mgmt/metrics.py 定稿形状):每行 node_id 是单个节点、带 node_ip / node_role;
# 键对不上 IP 且候选节点不止一个时 node_id 为空、键名在 dimension —— 这种点不参与按节点的对照

def _ip_rows(metric, node, ip, values, dimension=None, role=None):
    role = role or ("primary" if node == "dn_6001" else "standby")
    return tuple({"metric": metric, "node_id": node, "node_role": role if node else None, "node_ip": ip,
                  "interval_s": 60.0, "dimension": dimension,
                  "time": "2026-12-11 09:%02d:00" % i, "value": v} for i, v in enumerate(values))


def _two_nodes():
    return MgmtResult(METRICS_API, "ok", _ip_rows("sys001_cpu_usage", "dn_6001", "10.0.0.1", [40, 95, 96])
                      + _ip_rows("sys001_cpu_usage", "dn_6002", "10.0.0.2", [20, 30, 31]))


@pytest.mark.parametrize("named", ["10.0.0.2", "dn_6002", "standby", "STANDBY"])
def test_curve_picked_by_node_id_ip_or_role(named):
    curve = alert_platform.pick_curve(_two_nodes(), named, am.HIGH, "2026-12-11 09:01:00")
    assert (curve.node, curve.node_ip, curve.node_role, curve.now_value) == ("dn_6002", "10.0.0.2", "standby", 31.0)


def test_node_is_matched_exactly_not_by_substring():
    """点名 dn_600 不能认成 dn_6001 / dn_6002;认不出时退回「过高取最高」。"""
    assert alert_platform.pick_curve(_two_nodes(), "dn_600", am.HIGH, "").node == "dn_6001"
    assert alert_platform.pick_curve(_two_nodes(), "", am.LOW, "").node == "dn_6002", "过低类取最低的一条"


def test_points_not_attributed_to_a_node_are_left_out():
    rows = (_ip_rows("sys001_cpu_usage", "dn_6001", "10.0.0.1", [20, 21, 22])
            + _ip_rows("sys001_cpu_usage", None, None, [99, 99, 99], dimension="10.9.9.9"))
    curve = alert_platform.pick_curve(MgmtResult(METRICS_API, "ok", rows), "", am.HIGH, "")
    assert (curve.node, curve.peak) == ("dn_6001", 22.0), "归不到节点的 99 不能被当成某个节点的峰值"
    only_stray = MgmtResult(METRICS_API, "ok", rows[3:])
    assert alert_platform.pick_curve(only_stray, "", am.HIGH, "") is None


def test_unmatched_keys_on_a_single_node_stay_separate_curves_and_down_time_is_skipped():
    rows = (_ip_rows("sys001_cpu_usage", "dn_6001", None, [10, 12, 11], dimension="avg")
            + _ip_rows("sys001_cpu_usage", "dn_6001", None, [70, None, 88], dimension="max"))
    curve = alert_platform.pick_curve(MgmtResult(METRICS_API, "ok", rows), "dn_6001", am.HIGH, "")
    assert (curve.node, curve.peak, len(curve.points)) == ("dn_6001(max)", 88.0, 2), "两个键不并;宕机的空值不算点"


def test_unrecognised_ips_on_a_single_node_instance_stay_separate_curves():
    """IP 认不出、平台 node_id 只列了一个节点:几条键都归给它、dimension 为空,按 node_ip 分开,不并成一条。"""
    rows = (_ip_rows("sys001_cpu_usage", "dn_6001", "10.9.9.1", [10, 12, 11])
            + _ip_rows("sys001_cpu_usage", "dn_6001", "10.9.9.2", [70, 90, 88]))
    curve = alert_platform.pick_curve(MgmtResult(METRICS_API, "ok", rows), "", am.HIGH, "")
    assert (curve.node_ip, curve.peak, len(curve.points)) == ("10.9.9.2", 90.0, 3)
