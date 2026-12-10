"""按需现查备节点对应的登记别名(common/env_profile/standby_probe.py,诊断里用,登录时不调)。

钉住:
  1. 已有结果(地址相同、别名档案里记着节点名)能对上要找的备节点时,一次也不现查;
  2. 对不上时只对尚未对上的登记别名现查 wdr.node_name,本次连接的实例不查,最多 MAX_PROBES 个;
  3. 现查连接沿用本次连接的端点与应用,只换 dataIp 与库名,不带本次会话的切库状态;
  4. 现查失败、造连接失败、超时都如实记进 failures,其余别名照常查;整批不超过截止时间;
  5. 引导语:对上写用哪个别名登录;对不上写「未能对应,登记的备库别名有:…」;都不含 IP;
  6. 非 api 模式没有别名可对,不现查。
"""
from __future__ import annotations

import pathlib
import sys
import time

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import config  # noqa: E402
from common.config import Connection, InstanceAlias  # noqa: E402
from common.env_profile import node_name, schema, standby_map, standby_probe, store  # noqa: E402
from common.grmp.errors import QueryError  # noqa: E402

SELF_IP = "192.0.2.1"
ALIASES = (
    InstanceAlias("main-db", SELF_IP, "appdb", "主实例"),
    InstanceAlias("replica-a", "192.0.2.2", "appdb", "同城备"),
    InstanceAlias("replica-b", "192.0.2.3", "appdb", "异地备"),
)
NODES = {"192.0.2.2": "node_x", "192.0.2.3": "node_y"}


def _conn(driver="grmp"):
    return Connection(name="main", type="gaussdb", host="mw", port=8, database="appdb", user="grmp", driver=driver,
                      data_ip=SELF_IP if driver == "grmp" else "", route_db="appdb", app="api")


def _rows(*pairs):
    return [{"application_name": n, "client_addr": a, "sync_state": "Async", "state": "Streaming"} for n, a in pairs]


class _Runner:
    def __init__(self, ip, log, *, fail=False, delay=0.0):
        self.ip, self.log, self.fail, self.delay = ip, log, fail, delay

    def run(self, script, values=None):
        self.log.append((self.ip, script))
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise QueryError("ERROR: connection refused")
        return [{"pgxc_node_name": NODES.get(self.ip, "")}]


def _factory(log, **kw):
    made = []

    def make(conn):
        made.append(conn)
        return _Runner(conn.data_ip, log, **kw.get(conn.data_ip, {}))
    return make, made


def _no_cache(key):
    return None


def test_address_match_needs_no_probe():
    log = []
    make, made = _factory(log)
    got = standby_probe.standby_alias_for(_rows(("node_x", "192.0.2.2/32")), _conn(), aliases=ALIASES,
                                          make_runner=make, load=_no_cache)
    assert got.alias_for("node_x") == "replica-a" and made == [] and got.probed == ()


def test_cached_node_name_needs_no_probe():
    log = []
    make, made = _factory(log)
    prof = schema.EnvProfile(config_layer=schema.ConfigLayer(replication={node_name.FIELD: "node_y"}))
    cached = {store.instance_key_of("192.0.2.3", "appdb"): prof}
    got = standby_probe.standby_alias_for(_rows(("node_y", "198.51.100.9/32")), _conn(), aliases=ALIASES,
                                          make_runner=make, load=cached.get)
    assert got.alias_for("node_y") == "replica-b" and made == []
    assert dict(got.by_node()) == {"node_y": "replica-b"}


def test_probe_pairs_by_live_node_name_and_skips_self():
    log = []
    make, made = _factory(log)
    rows = _rows(("node_x", "198.51.100.8/32"), ("node_y", "198.51.100.9/32"))
    got = standby_probe.standby_alias_for(rows, _conn(), aliases=ALIASES, make_runner=make, load=_no_cache)
    assert got.by_node() == {"node_x": "replica-a", "node_y": "replica-b"}
    assert {c.data_ip for c in made} == {"192.0.2.2", "192.0.2.3"}
    assert all(script == node_name.SCRIPT for _, script in log) and len(log) == 2
    assert got.probed == ("replica-a", "replica-b") and got.failures == () and got.remaining == ()
    assert all(p.how == standby_map.BY_NODE for p in got.pairs)


def test_wanted_node_already_matched_skips_probe_even_if_others_unmatched():
    log = []
    make, made = _factory(log)
    rows = _rows(("node_x", "192.0.2.2/32"), ("node_y", "198.51.100.9/32"))
    got = standby_probe.standby_alias_for(rows, _conn(), nodes=["node_x"], aliases=ALIASES, make_runner=make,
                                          load=_no_cache)
    assert got.alias_for("node_x") == "replica-a" and made == []
    assert [a.name for a in got.remaining] == ["replica-b"]


def test_probe_connection_keeps_endpoint_and_drops_routing_state():
    c = standby_probe.probe_connection(_conn(), ALIASES[2])
    assert (c.host, c.port, c.app, c.driver) == ("mw", 8, "api", "grmp")
    assert (c.data_ip, c.database, c.route_db, c.exec_database, c.name) == ("192.0.2.3", "appdb", "", "", "replica-b")


def test_at_most_max_probes():
    many = ALIASES[:1] + tuple(InstanceAlias("r%d" % i, "192.0.2.%d" % (10 + i), "appdb") for i in range(6))
    log = []
    make, made = _factory(log)
    got = standby_probe.standby_alias_for(_rows(("node_z", "198.51.100.9/32")), _conn(), aliases=many,
                                          make_runner=make, load=_no_cache)
    assert len(made) == standby_probe.MAX_PROBES and len(got.probed) == standby_probe.MAX_PROBES
    assert got.alias_for("node_z") == ""


def test_failures_are_reported_and_other_aliases_still_probed():
    log = []
    make, _ = _factory(log, **{"192.0.2.2": {"fail": True}})
    rows = _rows(("node_x", "198.51.100.8/32"), ("node_y", "198.51.100.9/32"))
    got = standby_probe.standby_alias_for(rows, _conn(), aliases=ALIASES, make_runner=make, load=_no_cache)
    assert got.by_node() == {"node_y": "replica-b"}
    assert len(got.failures) == 1 and got.failures[0].startswith("replica-a:")
    hint = got.hint("node_x")
    assert hint.startswith("复制视图里的备节点 node_x 未能对应，登记的备库别名有：replica-a（同城备）")
    assert "现查节点名失败：replica-a:" in hint


def test_runner_construction_error_only_affects_that_alias():
    log = []
    make, _ = _factory(log)

    def picky(conn):
        if conn.data_ip == "192.0.2.2":
            raise ValueError("no credential")
        return make(conn)
    rows = _rows(("node_y", "198.51.100.9/32"), ("node_x", "198.51.100.8/32"))
    got = standby_probe.standby_alias_for(rows, _conn(), aliases=ALIASES, make_runner=picky, load=_no_cache)
    assert got.by_node() == {"node_y": "replica-b"} and got.failures == ("replica-a:no credential",)


def test_slow_alias_times_out_within_deadline():
    log = []
    make, _ = _factory(log, **{"192.0.2.2": {"delay": 2.0}})
    rows = _rows(("node_x", "198.51.100.8/32"), ("node_y", "198.51.100.9/32"))
    started = time.monotonic()
    got = standby_probe.standby_alias_for(rows, _conn(), aliases=ALIASES, make_runner=make, load=_no_cache,
                                          timeout_s=0.3)
    assert time.monotonic() - started < 1.5
    assert got.by_node() == {"node_y": "replica-b"}
    assert any(f.startswith("replica-a:") and "超时" in f for f in got.failures)


def test_hint_for_match_names_alias_and_has_no_ip():
    log = []
    make, _ = _factory(log)
    got = standby_probe.standby_alias_for(_rows(("node_y", "198.51.100.9/32")), _conn(), aliases=ALIASES,
                                          make_runner=make, load=_no_cache)
    hint = got.hint("node_y")
    assert hint == ("复制视图里的备节点 node_y 是部署时登记的别名 replica-b（异地备；%s），用 `--alias replica-b` "
                    "登录这台备库查本机的日志回放" % standby_map.BY_NODE)
    assert "192.0.2." not in hint and "198.51.100." not in hint


def test_plain_node_names_are_accepted():
    log = []
    make, _ = _factory(log)
    got = standby_probe.standby_alias_for(["node_x"], _conn(), aliases=ALIASES, make_runner=make, load=_no_cache)
    assert got.alias_for("node_x") == "replica-a"


def test_non_api_connection_has_no_aliases_and_no_probe():
    log = []
    make, made = _factory(log)
    got = standby_probe.standby_alias_for(_rows(("node_x", "198.51.100.8/32")), _conn("gsql"), make_runner=make,
                                          load=_no_cache)
    assert made == [] and got.alias_for("node_x") == "" and got.remaining == ()
    assert got.hint("node_x") == "复制视图里的备节点 node_x 未能对应，登记的别名里已没有其他实例可选"


def test_conn_defaults_to_current_session(monkeypatch):
    log = []
    make, made = _factory(log)
    monkeypatch.setattr(config, "resolve", lambda name=None: _conn())
    got = standby_probe.standby_alias_for(_rows(("node_y", "198.51.100.9/32")), nodes=["node_y"], aliases=ALIASES,
                                          make_runner=make, load=_no_cache)
    assert got.alias_for("node_y") == "replica-b" and {c.data_ip for c in made} <= {"192.0.2.2", "192.0.2.3"}


def test_no_session_means_no_probe_and_says_so(monkeypatch):
    def not_logged_in(name=None):
        raise config.ConfigError("not logged in")
    monkeypatch.setattr(config, "resolve", not_logged_in)
    log = []
    make, made = _factory(log)
    got = standby_probe.standby_alias_for(_rows(("node_y", "198.51.100.9/32")), make_runner=make, load=_no_cache)
    assert made == [] and got.failures == (standby_probe.NO_SESSION,)
    assert got.hint("node_y").endswith("（现查节点名失败：%s）" % standby_probe.NO_SESSION)


def test_hint_purpose_is_configurable():
    log = []
    make, _ = _factory(log)
    got = standby_probe.standby_alias_for(["node_x"], _conn(), aliases=ALIASES, make_runner=make, load=_no_cache)
    assert got.hint("node_x", purpose="，用同一句原话再首诊一次").endswith("登录这台备库，用同一句原话再首诊一次")
