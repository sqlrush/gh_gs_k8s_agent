"""管控 API 登记(common/grmp/api_entry.py):加载校验、白名单记录往返、参数解析、拼平台请求、响应过滤。"""
import json
import pathlib

import pytest

from common.grmp import api_entry as ae
from common.grmp.api_registry import ApiRegistry
from common.grmp.registry import Registry, api_yaml_paths, sql_yaml_paths

REGISTRY = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "registry"

BASE = {
    "name": "api.tpops.monitor.metrics", "kind": "api", "product": "tpops", "method": "POST",
    "path": "/v3/monitor/metrics", "readonly": True,
    "params": [
        {"key": "instance_id", "type": "STRING", "in": "body", "path": "instances[0].instance_id"},
        {"key": "node_ids", "type": "STRING_LIST", "in": "body", "path": "instances[0].node_ids", "required": False},
        {"key": "metric_names", "type": "STRING_LIST", "in": "body"},
        {"key": "start_time", "type": "EPOCH_MS", "in": "body"},
        {"key": "end_time", "type": "EPOCH_MS", "in": "body"},
    ],
    "fixed": {"is_latest_point_only": "false"},
    "response": {"keep": ["metric_infos"], "drop": ["metric_infos[].download_hint"]},
    "limits": {"timeout_s": 10, "max_window_hours": 24},
}


def entry(**over):
    return ae.parse_entry({**BASE, **over}, "t")


def test_every_registered_api_loads_and_round_trips():
    entries = ApiRegistry(REGISTRY).entries()
    assert {e.name for e in entries} >= {"api.tpops.monitor.metrics", "api.gaussdb.instance.list"}
    for e in entries:
        rec = e.to_record()
        assert rec.script_type == "API" and rec.readonly
        back = ae.entry_from_record(rec)
        assert back.spec() == e.spec()
        assert [p.type for p in rec.params] == [ae.PARAM_TYPES[p.type] for p in e.params]


def test_sql_registry_skips_api_dir():
    sql = sql_yaml_paths(REGISTRY)
    assert sql and not any("/api/" in p.as_posix() for p in sql)
    assert api_yaml_paths(REGISTRY)
    assert not any(n.startswith("api.") for n in Registry(REGISTRY).names())


@pytest.mark.parametrize("over,msg", [
    ({"readonly": False}, "只读"),
    ({"kind": "sql"}, "kind"),
    ({"name": "api.tpops.Monitor"}, "name"),
    ({"product": "gaussdb"}, "product"),
    ({"method": "DELETE"}, "method"),
    ({"path": "/v3/x?a=1"}, "path"),
    ({"path": "/v3/{instance_id}/x"}, "路径占位"),
    ({"params": [{"key": "project_id", "type": "STRING", "in": "body"}]}, "project_id"),
    ({"params": [{"key": "x", "type": "FLOAT", "in": "body"}]}, "类型"),
    ({"method": "GET", "fixed": {}}, "GET 没有 body"),
    ({"fixed": {"metric_names": "x"}}, "重复"),
    ({"limits": {"timeout_s": 99}}, "timeout_s"),
    ({"response": {"drop": ["a..b"]}}, "drop"),
    ({"extra": 1}, "未知顶层键"),
])
def test_invalid_entries_are_refused(over, msg):
    with pytest.raises(ae.ApiEntryError, match=msg):
        entry(**over)


def test_path_params_must_be_declared_and_required():
    e = ae.parse_entry({**BASE, "method": "GET", "path": "/gaussdb/v3/{project_id}/instances/{instance_id}/components",
                        "params": [{"key": "instance_id", "type": "STRING", "in": "path"}], "fixed": None}, "t")
    req = ae.build_request(e, ae.parse_values(e, {"instance_id": "abc"}), {"project_id": "p1"})
    assert req.path == "/gaussdb/v3/p1/instances/abc/components" and req.body is None and req.query == {}
    with pytest.raises(ae.ApiEntryError, match="路径参数必填"):
        ae.parse_entry({**BASE, "method": "GET", "path": "/x/{instance_id}", "fixed": None,
                        "params": [{"key": "instance_id", "type": "STRING", "in": "path", "required": False}]}, "t")


def test_parse_values_types_and_required():
    e = entry()
    typed = ae.parse_values(e, {"instance_id": "i1", "metric_names": '["cpu_usage","mem_usage"]',
                                "start_time": "1765400000000", "end_time": "1765403600000"})
    assert typed == {"instance_id": "i1", "metric_names": ["cpu_usage", "mem_usage"],
                     "start_time": 1765400000000, "end_time": 1765403600000}
    with pytest.raises(ae.ApiEntryError, match="缺少必填参数 metric_names"):
        ae.parse_values(e, {"instance_id": "i1", "start_time": "1765400000000", "end_time": "1765403600000"})
    with pytest.raises(ae.ApiEntryError, match="未声明参数"):
        ae.parse_values(e, {"instance_id": "i1", "project_id": "x"})
    with pytest.raises(ae.ApiEntryError, match="EPOCH_MS"):
        ae.parse_values(e, {"instance_id": "i1", "metric_names": "[]", "start_time": "1765400000",
                            "end_time": "1765403600000"})
    with pytest.raises(ae.ApiEntryError, match="JSON 字符串数组"):
        ae.parse_values(e, {"instance_id": "i1", "metric_names": "cpu", "start_time": "1765400000000",
                            "end_time": "1765403600000"})


def test_window_limit():
    e = entry()
    ok = {"start_time": 1765400000000, "end_time": 1765400000000 + 24 * 3600 * 1000}
    ae.check_window(e, ok)
    with pytest.raises(ae.ApiEntryError, match="24 小时"):
        ae.check_window(e, {**ok, "end_time": ok["end_time"] + 1})
    with pytest.raises(ae.ApiEntryError, match="早于"):
        ae.check_window(e, {"start_time": 2, "end_time": 1})


def test_build_request_nested_body_and_fixed_without_mutating():
    e = entry()
    typed = {"instance_id": "i1", "node_ids": ["n1"], "metric_names": ["cpu_usage"], "start_time": 1, "end_time": 2}
    before = json.dumps(typed, sort_keys=True)
    req = ae.build_request(e, typed, {"project_id": "p"})
    assert req.method == "POST" and req.path == "/v3/monitor/metrics" and req.query == {}
    assert req.body == {"is_latest_point_only": "false", "instances": [{"instance_id": "i1", "node_ids": ["n1"]}],
                        "metric_names": ["cpu_usage"], "start_time": 1, "end_time": 2}
    assert json.dumps(typed, sort_keys=True) == before


def test_get_fixed_goes_to_query():
    e = ApiRegistry(REGISTRY).find("api.gaussdb.instance.list")
    req = ae.build_request(e, ae.parse_values(e, {"limit": "50"}), {"project_id": "p9"})
    assert req.path == "/gaussdb/v3.3/p9/instances" and req.query == {"datastore_type": "GaussDB", "limit": 50}


def test_filter_response_keep_drop_and_sensitive_scrub():
    payload = {"metric_infos": [{"instance_id": "i1", "download_hint": "x",
                                 "metrics": [{"name": "cpu", "series": [1], "download_url": "https://x"}]}],
               "total": 1, "token": "t"}
    out = ae.filter_response(payload, ["metric_infos"], ["metric_infos[].download_hint"])
    assert out == {"metric_infos": [{"instance_id": "i1", "metrics": [{"name": "cpu", "series": [1]}]}]}
    assert payload["metric_infos"][0]["download_hint"] == "x"          # 不改入参
    assert ae.sensitive_keys(payload) == [
        "metric_infos[].download_hint", "metric_infos[].metrics[].download_url", "token"]
    assert ae.sensitive_keys(out) == []


def test_window_keys_and_string_times():
    e = ae.parse_entry({**BASE, "params": [
        {"key": "instance_id", "type": "STRING", "in": "body"},
        {"key": "begin_time", "type": "STRING", "in": "body"},
        {"key": "end_time", "type": "STRING", "in": "body"}],
        "limits": {"timeout_s": 10, "max_window_hours": 168, "window": ["begin_time", "end_time"]}}, "t")
    assert e.window == ("begin_time", "end_time")
    assert ae.entry_from_record(e.to_record()).window == ("begin_time", "end_time")
    ae.check_window(e, {"begin_time": "2026-12-04T09:00:00+0800", "end_time": "2026-12-11T09:00:00+08:00"})
    with pytest.raises(ae.ApiEntryError, match="168 小时"):
        ae.check_window(e, {"begin_time": "2026-12-04 08:59:59", "end_time": "2026-12-11 09:00:00"})
    with pytest.raises(ae.ApiEntryError, match="早于"):
        ae.check_window(e, {"begin_time": "2026-12-11T09:00:00Z", "end_time": "2026-12-11T08:00:00Z"})
    # 一个带时区一个不带:比不了,交给平台判
    ae.check_window(e, {"begin_time": "2026-11-01 00:00:00", "end_time": "2026-12-11T09:00:00+08:00"})
    with pytest.raises(ae.ApiEntryError, match="limits.window"):
        ae.parse_entry({**BASE, "limits": {"timeout_s": 10, "window": ["begin_time", "end_time"]}}, "t")


def test_default_window_not_written_into_spec():
    assert "window" not in entry().spec()["limits"]
