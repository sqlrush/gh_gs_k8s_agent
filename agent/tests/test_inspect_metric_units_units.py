"""平台监控读数带单位:写进事实、告警核实、拐点的平台数字都带上单位(百分比写成「35.8%」),写作照抄才对得上
数字出处。单位优先取平台「查询监控指标分组」给的(一次会话只查一次,辅助查询不单独记账),取不到按指标名常量表补,
再取不到就不带,不猜。"""
import time

from common.inspect import metric_units as mu, platform_probe as pp
from common.mgmt.result import MgmtResult

GROUPS_RAW = {"series": [{"name": "CPUMEMORY", "metrics": [{"name": "sys001_cpu_usage", "unit": "%"},
                                                           {"name": "sys016_cpu_load", "unit": "Count"}]},
                         {"name": "IOSTORAGE", "metrics": [{"name": "sys072_disk_read_throughput", "unit": "MB/s"},
                                                           {"name": "sys069_iops", "unit": "Count/s"}]}]}


class FakeSession:
    def __init__(self, enabled=True, ok=True):
        self.enabled, self.ok, self.fetched, self.memos = enabled, ok, [], {}

    def pick(self, *apis):
        return apis[0] if self.enabled else None

    def fetch(self, api, params=None):
        self.fetched.append((api, params))
        if not self.ok:
            return MgmtResult(api, "platform_error", note="HTTP 500")
        return MgmtResult(api, "ok", (), raw=GROUPS_RAW)

    def memo(self, key, compute):
        if key not in self.memos:
            self.memos[key] = compute()
        return self.memos[key]

    def settle(self, result):
        raise AssertionError("单位查询是辅助查询,不该记进覆盖账本")


def test_units_come_from_metric_groups_once_per_session():
    s = FakeSession()
    units = mu.platform_units(s)
    assert units == {"sys001_cpu_usage": "%", "sys016_cpu_load": "个", "sys072_disk_read_throughput": "MB/s",
                     "sys069_iops": "次/秒"}
    assert mu.platform_units(s) is units and len(s.fetched) == 1 and s.fetched[0][0] == "api.tpops.monitor.metric_groups"


def test_lookup_failure_or_no_platform_gives_no_units_and_no_ledger_entry():
    assert mu.platform_units(FakeSession(enabled=False)) == {}
    assert mu.platform_units(FakeSession(ok=False)) == {}
    assert mu.platform_units(None) == {} and mu.platform_units(object()) == {}


def test_unit_of_prefers_platform_then_table_then_nothing():
    assert mu.unit_of("sys072_disk_read_throughput", {"sys072_disk_read_throughput": "MB/s"}) == "MB/s"
    assert mu.unit_of("sys001_cpu_usage", {}) == "%"                  # 常量表:_usage 是百分比
    assert mu.unit_of("rds144_online_ratio") == "%"
    assert mu.unit_of("rds143_gaussv5_online_session") == "个"
    assert mu.unit_of("sys069_iops") == "次/秒"
    assert mu.unit_of("rds104_gaussv5_P95") == ""                     # 文档没写单位:不猜
    assert mu.unit_of("rds080_gaussv5_current_rto", {"rds080_gaussv5_current_rto": "s"}) == "s"


def test_attach_writes_percent_tight():
    assert mu.attach("35.8", "%") == "35.8%" and mu.attach("160", "个") == "160个" and mu.attach("12", "") == "12"


def _series(metric, values):
    rows = tuple({"metric": metric, "node_id": "n1", "node_role": "primary", "time": "2026-12-12 09:%02d:00" % i,
                  "value": v} for i, v in enumerate(values))
    return MgmtResult("api.tpops.monitor.metrics", "ok", rows, fetched_at="2026-12-12 10:00:00")


def test_curve_fact_summary_carries_units(monkeypatch):
    from common import mgmt
    monkeypatch.setattr(mgmt, "metric_series", lambda s, start=None, end=None, **kw: _series("sys001_cpu_usage",
                                                                                            [36.1, 35.8, 96.2]))
    fact = pp.probe(FakeSession(), time.monotonic() + 60, (pp.Probe("metric_series", "phenomenon"),)).facts[0]
    assert "最高 96.2%（2026-12-12 09:02:00）" in fact.summary and "最低 35.8%" in fact.summary
    monkeypatch.setattr(mgmt, "metric_series", lambda s, start=None, end=None, **kw: _series("rds104_gaussv5_P95",
                                                                                            [3.0, 9.0]))
    fact = pp.probe(object(), time.monotonic() + 60, (pp.Probe("metric_series", "phenomenon"),)).facts[0]
    assert "最高 9（" in fact.summary                                     # 不知道单位就不带
