"""登录建档记下本机节点名(common/env_profile/node_name.py)。

主库复制视图里的备节点按节点名出现;备机登录时知道「本机就是复制视图里的哪一台」、主库登录时用缓存的备库档案
对上别名,都靠档案里记着本机节点名。钉住:
  1. 建档时调一次本机的 wdr.node_name,结果记进 config_layer.replication["node_name"];
  2. 这条取不到时退回同一建档已采的 config.settings 里的 pgxc_node_name;有一处给出名字,另一处失败不算跳过项;
     两处都没有时失败照常留在跳过项里;
  3. 取不到时记空值(表示取过);复用缓存时,旧档案(本字段之前建的、没有这一项)顺带补采并落盘,「复用缓存」的
     判定不变;已有这一项(含空值)的档案不再调这条;
  4. 备机登录摘要出「本机节点名」;
  5. 纯函数,不改入参。
"""
from __future__ import annotations

import copy
import pathlib
import sys
from dataclasses import replace

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.config import Connection  # noqa: E402
from common.env_profile import collector, node_name, parsers, schema, standby_map, store  # noqa: E402
from common.grmp.errors import QueryError  # noqa: E402
from common.grmp.safe_call import SafeResult  # noqa: E402


def _fp(in_recovery):
    return {"version": "PostgreSQL 9.2.4 (openGauss 7.0.0-RC3 build x)", "start_time": "2026-12-01 00:00:00",
            "in_recovery": "1" if in_recovery else "0", "nondefault_guc_cnt": "1", "guc_md5": "m1", "stats_reset": ""}


class _Runner:
    def __init__(self, data, fail=()):
        self.data, self.fail, self.calls = dict(data), set(fail), []

    def run(self, script, values=None):
        self.calls.append(script)
        if script in self.fail:
            raise QueryError("ERROR: script not registered")
        return list(self.data.get(script, []))


def _conn():
    return Connection(name="inst", type="gaussdb", host="127.0.0.1", port=1, database="postgres", user="u")


def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))


def _base(in_recovery=False):
    return {"env.fingerprint": [_fp(in_recovery)],
            "env.version_probe": [{"item": "in_recovery", "val": "1" if in_recovery else "0"}]}


def _settings(name):
    return [{"name": node_name.PARAM, "setting": name, "unit": "", "boot_val": "", "source": "configuration file",
             "context": "postmaster"}]


def _skipped_node(profile):
    return [s for s in profile.monitor_layer.skipped_items if s.startswith(node_name.SCRIPT + ":")]


# ---------------------------------------------------------------- 解析与记入

def test_parse_reads_named_column_then_first_column():
    assert node_name.parse(SafeResult(script="x", ok=True, rows=[{"pgxc_node_name": " node_a "}])) == "node_a"
    assert node_name.parse(SafeResult(script="x", ok=True, rows=[{"name": "node_b"}])) == "node_b"
    assert node_name.parse(SafeResult(script="x", ok=False, error="boom")) == ""
    assert node_name.parse(SafeResult(script="x", ok=True, rows=[])) == ""
    assert node_name.parse(None) == ""


def test_attach_prefers_script_result_and_falls_back_to_settings_without_mutation():
    layer = schema.ConfigLayer(replication={"mode": "single_node", "standbys": [], "slots": []})
    params = schema.ParamLayer(nondefault_params=({"name": node_name.PARAM, "setting": "node_p"},))
    before = copy.deepcopy(layer.replication)
    got = node_name.attach(layer, SafeResult(script="x", ok=True, rows=[{"pgxc_node_name": "node_s"}]), params)
    assert got.replication[node_name.FIELD] == "node_s" and layer.replication == before
    assert node_name.attach(layer, SafeResult(script="x", ok=False, error="e"), params).replication[node_name.FIELD] \
        == "node_p"
    empty = node_name.attach(layer, None, schema.ParamLayer())
    assert empty.replication[node_name.FIELD] == "" and node_name.FIELD not in layer.replication


# ---------------------------------------------------------------- 建档

def test_login_profile_records_own_node_name(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    runner = _Runner({**_base(True), node_name.SCRIPT: [{"pgxc_node_name": "node_s"}]})
    profile, _ = collector.build_or_reuse_profile(runner, _conn())
    assert node_name.SCRIPT in runner.calls
    assert profile.config_layer.replication[node_name.FIELD] == "node_s"
    line = next(ln for ln in parsers.format_login_summary(profile).splitlines() if standby_map.SELF_HEAD in ln)
    assert "：node_s（本机即主库复制视图里的备节点 node_s；" in line


def test_script_failure_is_not_a_degradation_when_settings_has_the_name(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    runner = _Runner({**_base(), "config.settings": _settings("node_p")}, fail={node_name.SCRIPT})
    profile, _ = collector.build_or_reuse_profile(runner, _conn())
    assert profile.config_layer.replication[node_name.FIELD] == "node_p"
    assert _skipped_node(profile) == []


def test_script_failure_stays_in_skipped_items_when_no_name_anywhere(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    runner = _Runner(_base(), fail={node_name.SCRIPT})
    profile, _ = collector.build_or_reuse_profile(runner, _conn())
    assert profile.config_layer.replication[node_name.FIELD] == ""
    assert len(_skipped_node(profile)) == 1
    assert standby_map.SELF_HEAD not in parsers.format_login_summary(profile)


def test_reuse_backfills_old_profile_once_and_keeps_reuse_flag(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    first, _ = collector.build_or_reuse_profile(_Runner(_base()), _conn())
    assert first.config_layer.replication[node_name.FIELD] == ""
    # 模拟本字段之前建的旧档案:没有这一项
    old_repl = {k: v for k, v in first.config_layer.replication.items() if k != node_name.FIELD}
    store.save_profile(replace(first, config_layer=replace(first.config_layer, replication=old_repl)))
    runner = _Runner({**_base(), node_name.SCRIPT: [{"pgxc_node_name": "node_s"}]})
    again, reused = collector.build_or_reuse_profile(runner, _conn())
    assert reused is True and node_name.SCRIPT in runner.calls
    assert again.config_layer.replication[node_name.FIELD] == "node_s"
    assert node_name.of_profile(store.load_profile(store.instance_key_for(_conn()))) == "node_s"
    third = _Runner({**_base(), node_name.SCRIPT: [{"pgxc_node_name": "other"}]})
    _, reused3 = collector.build_or_reuse_profile(third, _conn())
    assert reused3 is True and node_name.SCRIPT not in third.calls


def test_backfill_leaves_recorded_profile_alone_even_when_empty():
    for value in ("node_s", ""):
        profile = schema.EnvProfile(config_layer=schema.ConfigLayer(replication={node_name.FIELD: value}))
        assert node_name.backfill(profile, SafeResult(script="x", ok=True, rows=[{"pgxc_node_name": "x"}])) is profile


def test_reuse_of_profile_built_with_the_field_does_not_call_again(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    collector.build_or_reuse_profile(_Runner(_base()), _conn())
    again = _Runner(_base())
    _, reused = collector.build_or_reuse_profile(again, _conn())
    assert reused is True and node_name.SCRIPT not in again.calls
