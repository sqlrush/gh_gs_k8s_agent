"""登录摘要「备节点 ↔ 实例别名」(common/env_profile/standby_map.py)。

复制视图里的备节点按节点名与复制通道地址出现,部署时登记的是别名与数据 IP;两边对不上时模型不知道该登录哪台备库。钉住:
  1. 复制地址(去掉掩码)与登记别名的 IP 相同 → 按地址对上;调用方给出别名的节点名时也能按节点名对上;
  2. 本次登录的实例自己不参与对应;一个别名只对一台备节点;
  3. 对不上的如实写「未能对应」,并列出尚未对上的登记别名(别名 + 说明),不猜;
  4. 输出里不出现任何 IP(别名的 IP、复制地址都不写);
  5. 没有备节点、没有登记别名、或登录的是备机时不出这一行;复用缓存时标明是建档时的记录;
  6. api 模式才取别名;配置读坏了不出这一行、不让登录失败;
  7. 纯函数,不改入参。
"""
from __future__ import annotations

import copy
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import config  # noqa: E402
from common.config import Connection, InstanceAlias  # noqa: E402
from common.env_profile import node_name, parsers, schema, standby_map, store  # noqa: E402

SELF_IP = "192.0.2.1"
ALIASES = (
    InstanceAlias("main-db", SELF_IP, "appdb", "主实例"),
    InstanceAlias("replica-a", "192.0.2.2", "appdb", "同城备"),
    InstanceAlias("replica-b", "192.0.2.3", "appdb", "异地备"),
)


def _sb(node, addr, sync="Sync", state="Streaming"):
    return {"application_name": node, "client_addr": addr, "state": state, "sync_state": sync, "lag_bytes": "0"}


def _repl(*rows):
    return {"mode": "primary_standby" if rows else "single_node", "standbys": list(rows), "slots": []}


def _line(text):
    return next((ln for ln in text.splitlines() if standby_map.HEAD in ln), "")


def _profile(repl, *, role="primary", built_at=""):
    return schema.EnvProfile(instance_key=SELF_IP + "__appdb", built_at=built_at,
                             version_layer=schema.VersionLayer(role=role),
                             config_layer=schema.ConfigLayer(replication=repl))


def _with_node(profile, node):
    params = schema.ParamLayer(nondefault_params=({"name": node_name.PARAM, "setting": node,
                                                   "source": "configuration file"},))
    return schema.EnvProfile(instance_key=profile.instance_key, built_at=profile.built_at,
                             version_layer=profile.version_layer, config_layer=profile.config_layer,
                             param_layer=params)


# ---------------------------------------------------------------- 对应规则

def test_host_of_strips_mask_and_brackets():
    assert standby_map.host_of("198.51.100.7/32") == "198.51.100.7"
    assert standby_map.host_of("[2001:db8::5]/128") == "2001:db8::5"
    assert standby_map.host_of(None) == ""


def test_address_match_names_alias_and_basis():
    repl = _repl(_sb("node_x", "192.0.2.2/32"), _sb("node_y", "192.0.2.3/32", sync="Async"))
    line = standby_map.summary_line(repl, ALIASES, self_ip=SELF_IP)
    assert "2 台备节点" in line
    assert "node_x（同步备） → replica-a（同城备；%s）" % standby_map.BY_ADDR in line
    assert "node_y（异步备） → replica-b（异地备；%s）" % standby_map.BY_ADDR in line
    assert "未能对应" not in line


def test_unmatched_lists_remaining_aliases_without_self():
    repl = _repl(_sb("node_x", "198.51.100.12/32"), _sb("node_y", "198.51.100.13/32", sync="Async"))
    line = standby_map.summary_line(repl, ALIASES, self_ip=SELF_IP)
    assert "node_x（同步备） → 未能对应" in line and "node_y（异步备） → 未能对应" in line
    assert "未能对应，登记的备库别名有：replica-a（同城备）、replica-b（异地备）" in line
    assert "main-db" not in line


def test_partial_match_lists_only_aliases_not_yet_used():
    repl = _repl(_sb("node_x", "192.0.2.2/32"), _sb("node_y", "198.51.100.13/32"))
    line = standby_map.summary_line(repl, ALIASES, self_ip=SELF_IP)
    assert "node_x（同步备） → replica-a" in line and "node_y（同步备） → 未能对应" in line
    assert line.endswith("登记的备库别名有：replica-b（异地备）（除本实例外、尚未对上的登记别名；"
                         "复制网段与业务网段分开部署时地址对不上属正常，登录后看「主备」一行确认是备机，"
                         "摘要里有「%s」时按它对）" % standby_map.SELF_HEAD)


def test_node_name_match_when_addresses_differ():
    repl = _repl(_sb("node_x", "198.51.100.12/32"), _sb("node_y", "198.51.100.13/32"))
    line = standby_map.summary_line(repl, ALIASES, self_ip=SELF_IP,
                                    node_names={"replica-a": "node_y", "replica-b": "node_x"})
    assert "node_x（同步备） → replica-b（异地备；%s）" % standby_map.BY_NODE in line
    assert "node_y（同步备） → replica-a（同城备；%s）" % standby_map.BY_NODE in line
    assert "未能对应" not in line


def test_address_wins_over_node_name_and_alias_used_once():
    repl = _repl(_sb("node_x", "192.0.2.2/32"), _sb("node_y", "198.51.100.13/32"))
    got = standby_map.pair(standby_map.standbys_of(repl), ALIASES, self_ip=SELF_IP,
                           node_names={"replica-a": "node_y"})
    assert [(p.standby.node, p.alias, p.how) for p in got] == [("node_x", "replica-a", standby_map.BY_ADDR),
                                                              ("node_y", "", "")]


def test_self_instance_never_paired():
    repl = _repl(_sb("node_x", SELF_IP + "/32"))
    got = standby_map.pair(standby_map.standbys_of(repl), ALIASES, self_ip=SELF_IP)
    assert got[0].alias == ""


def test_all_unmatched_and_no_other_alias():
    repl = _repl(_sb("node_x", "198.51.100.12/32"))
    line = standby_map.summary_line(repl, ALIASES[:1], self_ip=SELF_IP)
    assert line.endswith("未能对应的备节点，登记的别名里已没有其他实例可选")


def test_non_streaming_state_and_unknown_sync_are_shown():
    repl = _repl(_sb("node_x", "192.0.2.2/32", sync="Potential", state="Catchup"), _sb("", "192.0.2.3/32", sync=""))
    line = standby_map.summary_line(repl, ALIASES, self_ip=SELF_IP)
    assert "node_x（候选同步备，Catchup） → replica-a" in line
    assert "（未报节点名） → replica-b" in line


def test_output_never_contains_ip():
    repl = _repl(_sb("node_x", "192.0.2.2/32"), _sb("node_y", "198.51.100.13/32"))
    line = standby_map.summary_line(repl, ALIASES, self_ip=SELF_IP)
    assert line and "192.0.2." not in line and "198.51.100." not in line


def test_no_line_without_standbys_or_aliases():
    assert standby_map.summary_line(_repl(), ALIASES, self_ip=SELF_IP) == ""
    assert standby_map.summary_line({}, ALIASES, self_ip=SELF_IP) == ""
    assert standby_map.summary_line(_repl(_sb("node_x", "192.0.2.2/32")), (), self_ip=SELF_IP) == ""


def test_pure_inputs_untouched():
    repl = _repl(_sb("node_x", "192.0.2.2/32"))
    before = copy.deepcopy(repl)
    standby_map.summary_line(repl, ALIASES, self_ip=SELF_IP, node_names={"replica-b": "node_x"})
    assert repl == before


# ---------------------------------------------------------------- 进登录摘要

def test_login_summary_on_primary_has_the_line():
    repl = _repl(_sb("node_x", "192.0.2.2/32"))
    text = parsers.format_login_summary(_profile(repl), data_ip=SELF_IP, aliases=ALIASES)
    assert "node_x（同步备） → replica-a" in _line(text)
    assert "（本实例复制视图里 1 台备节点；" in _line(text)


def test_login_summary_on_standby_or_without_aliases_has_no_line():
    repl = _repl(_sb("node_x", "192.0.2.2/32"))
    assert _line(parsers.format_login_summary(_profile(repl, role="standby"), data_ip=SELF_IP, aliases=ALIASES)) == ""
    assert _line(parsers.format_login_summary(_profile(repl))) == ""


def test_login_summary_from_cache_is_labelled():
    repl = _repl(_sb("node_x", "192.0.2.2/32"))
    text = parsers.format_login_summary(_profile(repl, built_at="2026-12-01T08:05:00+08:00"), from_cache=True,
                                        data_ip=SELF_IP, aliases=ALIASES)
    assert "（建档时 12-01 08:05 的记录；本实例复制视图里" in _line(text)


def test_login_summary_matches_by_cached_node_names():
    repl = _repl(_sb("node_x", "198.51.100.12/32"), _sb("node_y", "198.51.100.13/32", sync="Async"))
    text = parsers.format_login_summary(_profile(repl), data_ip=SELF_IP, aliases=ALIASES,
                                        node_names={"replica-b": "node_y"})
    line = _line(text)
    assert "node_y（异步备） → replica-b（异地备；%s）" % standby_map.BY_NODE in line
    assert "node_x（同步备） → 未能对应" in line and "登记的备库别名有：replica-a（同城备）" in line


def test_standby_login_shows_own_node_name_only_when_known():
    text = parsers.format_login_summary(_with_node(_profile(_repl(), role="standby"), "node_y"),
                                        data_ip=SELF_IP, aliases=ALIASES)
    assert "- **%s**：node_y（" % standby_map.SELF_HEAD in text
    assert _line(parsers.format_login_summary(_profile(_repl(), role="standby"))) == ""
    assert standby_map.SELF_HEAD not in parsers.format_login_summary(_profile(_repl(), role="standby"))


def test_cached_node_names_falls_back_to_postgres_profile_and_skips_self():
    cached = {store.instance_key_of("192.0.2.2", "postgres"): _with_node(_profile(_repl()), "node_x"),
              store.instance_key_of(SELF_IP, "appdb"): _with_node(_profile(_repl()), "node_self")}
    got = standby_map.cached_node_names(ALIASES, SELF_IP, load=cached.get)
    assert got == {"replica-a": "node_x"}


# ---------------------------------------------------------------- 登录脚本取别名

def _conn(driver):
    return Connection(name="c", type="gaussdb", host="h", port=1, database="appdb", user="u", driver=driver,
                      data_ip=SELF_IP if driver == "grmp" else "")


def test_alias_context_only_in_api_mode(monkeypatch):
    monkeypatch.setattr(config, "instance_aliases", lambda: list(ALIASES))
    monkeypatch.setattr(store, "load_profile", lambda key: None)
    assert standby_map.alias_context(_conn("gsql")) == {}
    assert standby_map.alias_context(_conn("grmp")) == {"data_ip": SELF_IP, "aliases": ALIASES, "node_names": {}}


def test_alias_context_reads_node_names_from_cached_profiles(monkeypatch):
    monkeypatch.setattr(config, "instance_aliases", lambda: list(ALIASES))
    cached = {store.instance_key_of("192.0.2.3", "appdb"): _with_node(_profile(_repl(), role="standby"), "node_y"),
              store.instance_key_of(SELF_IP, "appdb"): _with_node(_profile(_repl()), "node_self")}
    monkeypatch.setattr(store, "load_profile", lambda key: cached.get(key))
    assert standby_map.alias_context(_conn("grmp"))["node_names"] == {"replica-b": "node_y"}


def test_alias_context_tolerates_broken_config(monkeypatch):
    def broken():
        raise config.ConfigError("parse config.yaml: bad")
    monkeypatch.setattr(config, "instance_aliases", broken)
    assert standby_map.alias_context(_conn("grmp")) == {}
