"""grmp-mock 的管控 API 条目(v1.7.0 巡检镜像设计 §4,回放 mock 设计 §3.1):

  接口一  API 条目 cmd_type=API、cmd=规范化 JSON、param.required 取登记(不是 SQL 的一律必填)
  接口二  parse_values → check_window → 失败注入 → 平台 → filter_response → {"type": "json", "data": …}
          失败只有三种 msg(平台报错 / 超时 / 参数不合法),一律 HTTP 200 + status=failed、无 result
  开关    --fail-api / --fail-api-status / --api-latency / --project-id / --api-fixtures;SQL 的 --fail-all 对 API 不生效
  登记    grmp_register 先 SQL 后 API 分配 id;--no-api;--dml-out 含 API;--api-dml-out 只含 API,不跟路径时为 scripts-api.sql
  评测    EVAL_WL_DROP=api.* 一次删掉全部 API 条目
"""
import importlib.util
import json
import pathlib
import sqlite3
import sys

import pytest
import yaml

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.grmp import script as sc  # noqa: E402
from common.grmp.api_entry import parse_entry, sensitive_keys  # noqa: E402
from common.grmp.placeholder import ParamDef  # noqa: E402
from common.grmp.settings import Settings  # noqa: E402
from grmp_middleware import grmp_register  # noqa: E402
from grmp_middleware.grmp_mock import __main__ as mock_main  # noqa: E402
from grmp_middleware.grmp_mock import access_log as alog  # noqa: E402
from grmp_middleware.grmp_mock import api_invoke, api_platform as ap  # noqa: E402
from grmp_middleware.grmp_mock import instances as inst, server, store as st  # noqa: E402
from grmp_middleware.grmp_mock.replay.model import platform_ids  # noqa: E402

LIST_PATH = "/example/grmp/diagnostic/agent/common-operations"
INVOKE_PATH = LIST_PATH + "/invoke"
TOKEN = "0123456789abcdef0123456789abcdef"
DATA_IP = "10.0.0.9"
PROJECT = "0123456789abcdef0123456789abcdef"
REPLAY_WL = _ROOT.parent / "eval" / "harbor" / "env" / "grmp" / "replay_wl.py"

INSTANCES_RAW = {
    "name": "api.gaussdb.instance.list", "kind": "api", "product": "gaussdb", "method": "GET",
    "path": "/gaussdb/v3.3/{project_id}/instances", "readonly": True, "title": "查询数据库实例列表(v3.3)",
    "params": [{"key": "id", "type": "STRING", "in": "query", "required": False},
               {"key": "limit", "type": "INTEGER", "in": "query", "required": False}],
    "fixed": {"datastore_type": "GaussDB"},
    "response": {"keep": ["total_count", "instances"], "drop": ["instances[].volume"]},
    "limits": {"timeout_s": 3},
}
METRICS_RAW = {
    "name": "api.tpops.monitor.metrics", "kind": "api", "product": "tpops", "method": "POST",
    "path": "/v3/monitor/metrics", "readonly": True,
    "params": [{"key": "instance_id", "type": "STRING", "in": "body", "path": "instances[0].instance_id"},
               {"key": "node_ids", "type": "STRING_LIST", "in": "body", "path": "instances[0].node_ids",
                "required": False},
               {"key": "start_time", "type": "EPOCH_MS", "in": "body"},
               {"key": "end_time", "type": "EPOCH_MS", "in": "body"}],
    "fixed": {"is_latest_point_only": "false"},
    "response": {"keep": ["metric_infos"], "drop": []},
    "limits": {"timeout_s": 10, "max_window_hours": 24},
}
PAYLOAD = {
    "total_count": 1,
    "instances": [{"id": "x" * 32 + "in14", "port": 8000, "ha": {"sync": True},
                   "volume": {"type": "ULTRAHIGH", "size": 100},
                   "ssl_cert_download_url": "https://h/cert", "nodes": [{"id": "n1", "password": "p"}]}],
    "request_id": "r-1",
}


class FakePlatform:
    """记下收到的平台请求,回一个固定的响应体(含该被过滤掉的字段)。"""

    def __init__(self, payload=None, error=None):
        self.calls = []
        self.payload = PAYLOAD if payload is None else payload
        self.error = error

    def execute_api(self, entry, typed, request, conn_name):
        self.calls.append((entry.name, dict(typed), request, conn_name))
        if self.error is not None:
            raise self.error
        return self.payload


class _Db:
    def set_statement_timeout(self, _s):
        pass

    def query(self, sql):
        return ["ok"], [("1",)]

    def close(self):
        pass


def _store(tmp_path):
    store = st.ScriptStore(tmp_path / "wl.db")
    store.register(sc.ScriptRecord(script_name="health.overview", script_content="SELECT 1 AS ok"))
    for raw in (INSTANCES_RAW, METRICS_RAW):
        store.register(parse_entry(raw, raw["name"]).to_record())
    return store


def _app(tmp_path, backend=None, options=None, sleeps=None, **kw):
    opts = options or api_invoke.ApiOptions(project_id=PROJECT)
    return server.App(store=_store(tmp_path), instances=inst.InstanceMap({DATA_IP: "og"}), token=TOKEN,
                      settings=Settings(), open_db=lambda name, read_only=True, database="": _Db(),
                      backend=backend, api=opts, api_sleep=(sleeps.append if sleeps is not None else lambda s: None),
                      **kw)


def _list(app):
    body = json.dumps({"dataIp": DATA_IP, "limit": 100}).encode()
    status, payload = app.handle("POST", LIST_PATH, {"auth": TOKEN}, body)
    assert status == 200 and payload["code"] == "0"
    return {d["cmd_name"]: d for d in payload["result"]["list"]}


def _invoke(app, name, values=None):
    sid = _list(app)[name]["id"]
    body = {"dataIp": DATA_IP, "id": sid,
            "param": [{"param_name": k, "param_value": v} for k, v in (values or {}).items()]}
    return app.handle("POST", INVOKE_PATH, {"auth": TOKEN}, json.dumps(body).encode())


class _Backend(FakePlatform):
    """回放后端的替身:有 execute_api(管控 API),也有 SQL 的 execute(回一行)。"""

    def __init__(self, payload=None, error=None):
        super().__init__(payload, error)
        self.sql_calls = []

    def execute(self, record, values, conn_name, settings, **kw):
        self.sql_calls.append(record.script_name)
        return {"type": "array", "data": [{"ok": "1"}]}


# -- 接口一 -------------------------------------------------------------------------------------

def test_listing_includes_api_entries_with_registered_required_flags(tmp_path):
    listing = _list(_app(tmp_path))
    item = listing["api.gaussdb.instance.list"]
    assert item["cmd_type"] == "API" and item["description"] == "api.gaussdb.instance.list"
    spec = json.loads(item["cmd"])
    assert spec["method"] == "GET" and spec["path"] == "/gaussdb/v3.3/{project_id}/instances"
    assert item["cmd"] == parse_entry(INSTANCES_RAW, "x").to_record().script_content     # 规范化 JSON 原样
    assert {p["param_name"]: (p["data_type"], p["required"]) for p in item["param"]} == {
        "id": ("String", False), "limit": ("Integer", False)}
    metrics = {p["param_name"]: p["required"] for p in listing["api.tpops.monitor.metrics"]["param"]}
    assert metrics == {"instance_id": True, "node_ids": False, "start_time": True, "end_time": True}
    assert listing["health.overview"]["cmd_type"] == "SQL"
    assert [p["required"] for p in listing["health.overview"]["param"]] == []


def test_listing_survives_a_broken_api_record(tmp_path, capsys):
    store = _store(tmp_path)
    store.register(sc.ScriptRecord(script_name="api.gaussdb.broken.one", script_content="{not json",
                                   script_type="API", params=(ParamDef(key="a", type="STRING"),)))
    app = server.App(store=store, instances=inst.InstanceMap({DATA_IP: "og"}), token=TOKEN, settings=Settings(),
                     api=api_invoke.ApiOptions(project_id=PROJECT))
    item = _list(app)["api.gaussdb.broken.one"]
    assert item["param"][0]["required"] is True                       # 退回公共写法
    assert "还原不出登记" in capsys.readouterr().err
    status, payload = _invoke(app, "api.gaussdb.broken.one", {"a": "1"})
    assert status == 200 and payload["status"] == "failed" and payload["msg"].startswith("管控接口登记不合法:")


# -- 接口二:成功 ---------------------------------------------------------------------------------

def test_invoke_success_envelope_filters_and_keeps_native_types(tmp_path):
    backend = _Backend()
    status, payload = _invoke(_app(tmp_path, backend=backend), "api.gaussdb.instance.list", {"limit": "5"})
    assert status == 200 and payload["status"] == "finished" and payload["task_id"].startswith("grmp-")
    assert payload["result"]["type"] == "json"
    data = payload["result"]["data"]
    assert set(data) == {"total_count", "instances"}                  # keep:request_id 不回
    inst0 = data["instances"][0]
    assert "volume" not in inst0                                      # drop:instances[].volume
    assert "ssl_cert_download_url" not in inst0 and "password" not in inst0["nodes"][0]   # 一律敏感
    assert inst0["port"] == 8000 and inst0["ha"]["sync"] is True       # 原生类型,不渲染成字符串
    assert sensitive_keys(data) == []
    name, typed, request, conn = backend.calls[0]
    assert typed == {"limit": 5} and conn == "og"
    assert request.path == "/gaussdb/v3.3/%s/instances" % PROJECT
    assert request.query == {"datastore_type": "GaussDB", "limit": 5} and request.body is None
    assert PAYLOAD["instances"][0]["volume"]["size"] == 100            # 不改平台回的原对象


def test_post_body_is_built_from_registration(tmp_path):
    backend = _Backend(payload={"metric_infos": [{"metric_name": "cpu_usage", "values": [1.5]}]})
    values = {"instance_id": "a" * 32 + "in14", "node_ids": '["n1"]', "start_time": "1765400000000",
              "end_time": "1765403600000"}
    status, payload = _invoke(_app(tmp_path, backend=backend), "api.tpops.monitor.metrics", values)
    assert status == 200 and payload["result"]["data"]["metric_infos"][0]["values"] == [1.5]
    body = backend.calls[0][2].body
    assert body["instances"] == [{"instance_id": "a" * 32 + "in14", "node_ids": ["n1"]}]
    assert body["is_latest_point_only"] == "false" and body["start_time"] == 1765400000000


# -- 接口二:参数不合法 -----------------------------------------------------------------------------

@pytest.mark.parametrize("values,reason", [
    ({"limit": "5", "bogus": "1"}, "api.gaussdb.instance.list 未声明参数 bogus"),
    ({"limit": "five"}, "api.gaussdb.instance.list 参数 limit 的取值 'five' 不是 INTEGER"),
])
def test_bad_params_are_refused_before_calling_the_platform(tmp_path, values, reason):
    backend = _Backend()
    status, payload = _invoke(_app(tmp_path, backend=backend), "api.gaussdb.instance.list", values)
    assert status == 200 and payload["status"] == "failed" and "result" not in payload
    assert payload["msg"] == "管控接口参数不合法:" + reason
    assert backend.calls == []


def test_missing_required_and_window_limit(tmp_path):
    backend = _Backend()
    app = _app(tmp_path, backend=backend)
    _, payload = _invoke(app, "api.tpops.monitor.metrics", {"instance_id": "i", "start_time": "1765400000000"})
    assert payload["msg"] == "管控接口参数不合法:api.tpops.monitor.metrics 缺少必填参数 end_time"
    _, payload = _invoke(app, "api.tpops.monitor.metrics", {"instance_id": "i", "start_time": "1765400000000",
                                                            "end_time": str(1765400000000 + 25 * 3600 * 1000)})
    assert payload["msg"] == "管控接口参数不合法:api.tpops.monitor.metrics 时间窗超过 24 小时上限"
    assert backend.calls == []


def test_protocol_level_param_errors_use_the_same_prefix(tmp_path):
    app = _app(tmp_path, backend=_Backend())
    sid = _list(app)["api.gaussdb.instance.list"]["id"]
    body = {"dataIp": DATA_IP, "id": sid, "param": [{"param_name": "limit", "param_value": 5}]}
    status, payload = app.handle("POST", INVOKE_PATH, {"auth": TOKEN}, json.dumps(body).encode())
    assert status == 200 and payload["msg"].startswith("管控接口参数不合法:param_value 必须是字符串")


# -- 失败注入、时延、平台 ----------------------------------------------------------------------------

def test_fail_api_pattern_returns_platform_error_and_leaves_others_alone(tmp_path):
    backend = _Backend()
    opts = api_invoke.ApiOptions(project_id=PROJECT, fail_patterns=("api.gaussdb.*",))
    app = _app(tmp_path, backend=backend, options=opts)
    status, payload = _invoke(app, "api.gaussdb.instance.list")
    assert status == 200 and payload["status"] == "failed" and "result" not in payload
    assert payload["msg"] == "管控接口调用失败:HTTP 503 DBS.280005 服务暂不可用。"
    assert backend.calls == []
    _, ok = _invoke(app, "api.tpops.monitor.metrics", {"instance_id": "i", "start_time": "1765400000000",
                                                       "end_time": "1765400060000"})
    assert ok["status"] == "finished"


@pytest.mark.parametrize("status_code,code,msg,want", [
    (500, "", "", "管控接口调用失败:HTTP 500 DBS.280005 服务器错误。"),
    (400, "", "", "管控接口调用失败:HTTP 400 DBS.280001 参数错误。"),
    (403, "APIGW.0302", "拒绝访问", "管控接口调用失败:HTTP 403 APIGW.0302 拒绝访问"),
])
def test_fail_api_status_code_and_message(tmp_path, status_code, code, msg, want):
    opts = api_invoke.ApiOptions(project_id=PROJECT, fail_patterns=("*",), fail_status=status_code,
                                 fail_code=code, fail_msg=msg)
    _, payload = _invoke(_app(tmp_path, backend=_Backend(), options=opts), "api.gaussdb.instance.list")
    assert payload["msg"] == want


def test_sql_fail_switches_do_not_touch_api_and_fail_api_does_not_touch_sql(tmp_path):
    opts = api_invoke.ApiOptions(project_id=PROJECT, fail_patterns=("*",))
    app = _app(tmp_path, backend=None, options=api_invoke.ApiOptions(project_id=PROJECT), fail_scripts=("*",))
    status, payload = _invoke(app, "api.gaussdb.instance.list")
    assert status == 200 and "501" in payload["msg"]                  # 不是 400「agent诊断脚本执行失败」
    app2 = _app(tmp_path / "b", backend=None, options=opts)
    status, payload = _invoke(app2, "health.overview")
    assert status == 200 and payload["status"] == "finished"


def test_api_latency_past_timeout_returns_timeout_message(tmp_path):
    sleeps = []
    opts = api_invoke.ApiOptions(project_id=PROJECT, latency_s=7.5)
    backend = _Backend()
    status, payload = _invoke(_app(tmp_path, backend=backend, options=opts, sleeps=sleeps), "api.gaussdb.instance.list")
    assert status == 200 and payload["status"] == "failed" and "result" not in payload
    assert payload["msg"] == "管控接口调用超时(3s)"                      # 登记的 limits.timeout_s
    assert len(sleeps) == 1 and 2.9 < sleeps[0] <= 3.0                 # 只等到 timeout_s,不等满 7.5 秒


def test_api_latency_below_timeout_just_delays(tmp_path):
    sleeps = []
    opts = api_invoke.ApiOptions(project_id=PROJECT, latency_s=1.25)
    _, payload = _invoke(_app(tmp_path, backend=_Backend(), options=opts, sleeps=sleeps), "api.gaussdb.instance.list")
    assert payload["status"] == "finished" and sleeps == [1.25]


def test_timeout_wins_over_an_injected_platform_error(tmp_path):
    opts = api_invoke.ApiOptions(project_id=PROJECT, latency_s=30, fail_patterns=("*",))
    _, payload = _invoke(_app(tmp_path, backend=_Backend(), options=opts), "api.gaussdb.instance.list")
    assert payload["msg"] == "管控接口调用超时(3s)"


def test_sql_backend_has_no_platform(tmp_path):
    status, payload = _invoke(_app(tmp_path, backend=None), "api.gaussdb.instance.list")
    assert status == 200 and payload["status"] == "failed" and "result" not in payload
    assert payload["msg"] == "管控接口调用失败:HTTP 501 NotImplemented 本环境未接入管控平台"


def test_platform_error_from_backend_and_unexpected_crash(tmp_path, capsys):
    err = ap.ApiPlatformError(404, "DBS.200002", "实例不存在。")
    _, payload = _invoke(_app(tmp_path, backend=_Backend(error=err)), "api.gaussdb.instance.list")
    assert payload["msg"] == "管控接口调用失败:HTTP 404 DBS.200002 实例不存在。"
    _, payload = _invoke(_app(tmp_path / "b", backend=_Backend(error=KeyError("boom"))), "api.gaussdb.instance.list")
    assert payload["msg"] == "管控接口调用失败:HTTP 500 DBS.280005 服务器错误。"
    assert "KeyError" in capsys.readouterr().err                       # 程序错误的详情进 stderr,不吞


def test_api_fixtures_serve_filtered_static_bodies(tmp_path, capsys):
    fixtures = tmp_path / "fx"
    fixtures.mkdir()
    (fixtures / "api.gaussdb.instance.list.json").write_text(json.dumps(PAYLOAD), encoding="utf-8")
    (fixtures / "api.tpops.monitor.metrics.json").write_text("{bad", encoding="utf-8")
    opts = api_invoke.ApiOptions(project_id=PROJECT, fixtures_dir=fixtures)
    app = _app(tmp_path, backend=None, options=opts)
    _, payload = _invoke(app, "api.gaussdb.instance.list")
    assert payload["status"] == "finished"
    assert set(payload["result"]["data"]) == {"total_count", "instances"}
    assert "volume" not in payload["result"]["data"]["instances"][0]
    _, payload = _invoke(app, "api.tpops.monitor.metrics", {"instance_id": "i", "start_time": "1765400000000",
                                                            "end_time": "1765400060000"})
    assert payload["msg"] == "管控接口调用失败:HTTP 500 DBS.280005 服务器错误。"
    assert "读不了" in capsys.readouterr().err
    (fixtures / "api.tpops.monitor.metrics.json").unlink()
    _, payload = _invoke(app, "api.tpops.monitor.metrics", {"instance_id": "i", "start_time": "1765400000000",
                                                            "end_time": "1765400060000"})
    assert "HTTP 501" in payload["msg"]                                # 目录里没有 → 交给后面(这里是未接入)


def test_api_fixtures_fall_back_to_the_replay_backend(tmp_path):
    fixtures = tmp_path / "fx"
    fixtures.mkdir()
    backend = _Backend(payload={"total_count": 0, "instances": []})
    _, payload = _invoke(_app(tmp_path, backend=backend,
                              options=api_invoke.ApiOptions(project_id=PROJECT, fixtures_dir=fixtures)),
                         "api.gaussdb.instance.list")
    assert payload["result"]["data"] == {"total_count": 0, "instances": []} and len(backend.calls) == 1


COMPONENTS_RAW = {
    "name": "api.tpops.instance.components", "kind": "api", "product": "tpops", "method": "GET",
    "path": "/gaussdb/v3/instances/{instance_id}/components", "readonly": True,
    "params": [{"key": "instance_id", "type": "STRING", "in": "path"}],
    "response": {"keep": [], "drop": []},
    "limits": {"timeout_s": 10},
}
GROUPS_RAW = {
    "name": "api.tpops.monitor.metric_groups", "kind": "api", "product": "tpops", "method": "GET",
    "path": "/v3/monitor/metric-groups", "readonly": True,
    "params": [{"key": "name", "type": "STRING_LIST", "in": "query", "required": False}],
    "response": {"keep": [], "drop": []},
    "limits": {"timeout_s": 10},
}
ARRAY_BODY = [{"component_id": "c1", "role": "dn", "node_name": "dn_6001", "password": "p"},
              {"component_id": "c2", "role": "cn", "node_name": "cn_5001"}]


def _call(raw, values, platform):
    record = parse_entry(raw, raw["name"]).to_record()
    invoker = api_invoke.ApiInvoker(api_invoke.ApiOptions(project_id=PROJECT), platform, sleep=lambda s: None)
    return invoker.call(record, values, "og")


def test_keep_empty_returns_a_top_level_array_as_is_minus_sensitive_keys():
    out = _call(COMPONENTS_RAW, {"instance_id": "i" * 32 + "in14"}, FakePlatform(payload=ARRAY_BODY))
    assert out.ok and out.result["type"] == "json"
    assert out.result["data"] == [{"component_id": "c1", "role": "dn", "node_name": "dn_6001"},
                                  {"component_id": "c2", "role": "cn", "node_name": "cn_5001"}]
    out = _call(COMPONENTS_RAW, {"instance_id": "i"}, FakePlatform(payload={"a": 1, "b": [1, 2]}))
    assert out.result["data"] == {"a": 1, "b": [1, 2]}                  # keep 为空 = 对象也全回


def test_fixture_may_hold_a_top_level_array(tmp_path):
    fixtures = tmp_path / "fx"
    fixtures.mkdir()
    (fixtures / "api.tpops.instance.components.json").write_text(json.dumps(ARRAY_BODY), encoding="utf-8")
    platform = ap.FixturePlatform(fixtures, ap.NoPlatform())
    out = _call(COMPONENTS_RAW, {"instance_id": "i"}, platform)
    assert out.ok and [x["component_id"] for x in out.result["data"]] == ["c1", "c2"]
    assert sensitive_keys(out.result["data"]) == []


def test_string_list_query_param_reaches_the_platform_as_a_list():
    platform = FakePlatform(payload={"metric_groups": []})
    out = _call(GROUPS_RAW, {"name": json.dumps(["cpu", "memory"])}, platform)
    assert out.ok
    request = platform.calls[0][2]
    assert request.query["name"] == ["cpu", "memory"]


def test_python_commands_are_still_refused(tmp_path):
    store = _store(tmp_path)
    store.register(sc.ScriptRecord(script_name="x.py_one", script_content="print(1)", script_type="PYTHON"))
    app = server.App(store=store, instances=inst.InstanceMap({DATA_IP: "og"}), token=TOKEN, settings=Settings())
    _, payload = _invoke(app, "x.py_one")
    assert payload["status"] == "failed" and "不支持 PYTHON 类型命令" in payload["msg"]


# -- 访问日志 -----------------------------------------------------------------------------------

def test_access_log_records_api_calls_with_kind_and_params(tmp_path):
    log = alog.AccessLog(tmp_path / "access.jsonl")
    app = _app(tmp_path, backend=_Backend(), access_log=log, log_params=True)
    _invoke(app, "api.gaussdb.instance.list", {"limit": "5"})
    _invoke(app, "api.gaussdb.instance.list", {"limit": "x"})
    _invoke(app, "health.overview")
    lines = [json.loads(x) for x in log.path.read_text(encoding="utf-8").splitlines()]
    calls = [x for x in lines if x["op"] == "invoke"]
    assert all(0 < x["started_ms"] <= x["finished_ms"] for x in calls)
    assert [(x["script"], x["ok"], x.get("kind")) for x in calls] == [
        ("api.gaussdb.instance.list", True, "api"), ("api.gaussdb.instance.list", False, "api"),
        ("health.overview", True, None)]
    assert calls[0]["params"] == {"limit": "5"} and calls[1]["msg"].startswith("管控接口参数不合法:")


# -- 命令行开关 ---------------------------------------------------------------------------------

def test_main_parses_api_switches_and_validates_them(tmp_path):
    fixtures = tmp_path / "fx"
    fixtures.mkdir()
    args = mock_main.build_parser().parse_args([
        "--fail-api", "api.tpops.*", "--fail-api", "api.gaussdb.backup.*", "--fail-api-status", "500",
        "--api-latency", "12", "--project-id", PROJECT, "--api-fixtures", str(fixtures)])
    opts = mock_main.api_options(args)
    assert opts.fail_patterns == ("api.tpops.*", "api.gaussdb.backup.*") and opts.fail_status == 500
    assert opts.latency_s == 12 and opts.project_id == PROJECT and opts.fixtures_dir == fixtures
    default = mock_main.api_options(mock_main.build_parser().parse_args([]))
    assert default.project_id == platform_ids.project_id(platform_ids.SQL_BACKEND_SEED)
    assert len(default.project_id) == 32 and default.fail_patterns == () and default.latency_s == 0
    for bad in (["--project-id", "ABC"], ["--fail-api-status", "200"], ["--api-latency", "-1"],
                ["--api-fixtures", str(tmp_path / "nope")]):
        with pytest.raises(ValueError):
            mock_main.api_options(mock_main.build_parser().parse_args(bad))


def test_main_refuses_to_start_with_bad_api_switches(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GRMP_AUTH_TOKEN", TOKEN)
    rc = mock_main.main(["--db", str(tmp_path / "wl.db"), "--instances", str(tmp_path / "none.yaml"),
                         "--project-id", "not-hex"])
    assert rc == 2 and "管控 API 开关有问题" in capsys.readouterr().err


# -- 登记与 DML 导出 ----------------------------------------------------------------------------

def _registry(tmp_path):
    reg = tmp_path / "registry"
    (reg / "topsql").mkdir(parents=True)
    (reg / "topsql" / "top_sql.yaml").write_text(
        "name: topsql.top_sql\ndescription: t\nreadonly: true\nsql: |\n  SELECT 1 AS n\n", encoding="utf-8")
    for raw in (INSTANCES_RAW, METRICS_RAW):
        product, rest = raw["name"].split(".", 2)[1:]
        path = reg / "api" / product / ("%s.yaml" % rest)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return reg


def test_register_puts_sql_first_then_api_and_exports_both_dmls(tmp_path, capsys):
    reg = _registry(tmp_path)
    out, api_out = tmp_path / "all.sql", tmp_path / "api.sql"
    rc = grmp_register.main(["--registry", str(reg), "--db", str(tmp_path / "s.db"), "--dml-out", str(out),
                             "--api-dml-out", str(api_out)])
    assert rc == 0
    report = capsys.readouterr().out
    assert "管控 API 条目 2 条" in report
    records = st.ScriptStore(tmp_path / "s.db").list_all()
    assert [(r.id, r.script_name, r.script_type) for r in records] == [
        ("1", "topsql.top_sql", "SQL"), ("2", "api.gaussdb.instance.list", "API"),
        ("3", "api.tpops.monitor.metrics", "API")]
    text = out.read_text(encoding="utf-8")
    assert text.count("INSERT INTO grmp.grmp.script_config") == 3 and "'API'" in text
    assert "管控 API 条目 2 条" in text
    api_text = api_out.read_text(encoding="utf-8")
    assert api_text.startswith("-- GRMP 管控 API 登记 DML") and api_text.count("INSERT INTO") == 2
    assert "topsql.top_sql" not in api_text.split("\n\n", 1)[1]
    # 同一张表、同一种 INSERT:API 那份里的每一行都原样出现在总的那份里
    for line in api_text.splitlines():
        if line.startswith("INSERT"):
            assert line in text


def test_bare_api_dml_out_uses_the_delivery_file_name(tmp_path, monkeypatch):
    reg = _registry(tmp_path)
    out_dir = tmp_path / "delivery"
    assert grmp_register.main(["--registry", str(reg), "--db", str(tmp_path / "s.db"),
                               "--dml-out", str(out_dir / "scripts.sql"), "--api-dml-out"]) == 0
    api_text = (out_dir / grmp_register.API_DML_NAME).read_text(encoding="utf-8")
    assert grmp_register.API_DML_NAME == "scripts-api.sql" and api_text.count("INSERT INTO") == 2
    work = tmp_path / "cwd"
    work.mkdir()
    monkeypatch.chdir(work)
    assert grmp_register.main(["--registry", str(reg), "--db", str(tmp_path / "t.db"), "--api-dml-out"]) == 0
    assert (work / "scripts-api.sql").is_file()                        # 没给 --dml-out 就放当前目录
    assert not (work / "scripts.sql").exists()


def test_register_no_api_only_registers_sql(tmp_path):
    reg = _registry(tmp_path)
    assert grmp_register.main(["--registry", str(reg), "--db", str(tmp_path / "s.db"), "--no-api"]) == 0
    assert [r.script_name for r in st.ScriptStore(tmp_path / "s.db").list_all()] == ["topsql.top_sql"]
    assert grmp_register.main(["--registry", str(reg), "--db", str(tmp_path / "t.db"), "--no-api",
                               "--api-dml-out", str(tmp_path / "a.sql")]) == 2


def test_register_rejects_a_bad_api_entry_and_registers_nothing(tmp_path, capsys):
    reg = _registry(tmp_path)
    bad = dict(INSTANCES_RAW, name="api.gaussdb.instance.bad", readonly=False)
    (reg / "api" / "gaussdb" / "instance.bad.yaml").write_text(yaml.safe_dump(bad), encoding="utf-8")
    rc = grmp_register.main(["--registry", str(reg), "--db", str(tmp_path / "s.db")])
    assert rc == 1 and "readonly" in capsys.readouterr().err
    assert st.ScriptStore(tmp_path / "s.db").list_all() == []


def test_register_replace_keeps_ids_stable(tmp_path):
    reg = _registry(tmp_path)
    db = str(tmp_path / "s.db")
    assert grmp_register.main(["--registry", str(reg), "--db", db]) == 0
    before = {r.script_name: r.id for r in st.ScriptStore(tmp_path / "s.db").list_all()}
    assert grmp_register.main(["--registry", str(reg), "--db", db, "--replace"]) == 0
    assert {r.script_name: r.id for r in st.ScriptStore(tmp_path / "s.db").list_all()} == before


# -- 评测:EVAL_WL_DROP=api.* ------------------------------------------------------------------

def _replay_wl():
    spec = importlib.util.spec_from_file_location("replay_wl_under_test", REPLAY_WL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_eval_wl_drop_api_star_removes_every_api_entry(tmp_path):
    _store(tmp_path)
    wl = _replay_wl()
    con = sqlite3.connect(str(tmp_path / "wl.db"))
    try:
        dropped = wl.drop_scripts(con, wl.drop_patterns("api.*"))
        left = [r[0] for r in con.execute("SELECT script_name FROM script_config ORDER BY script_name")]
        local = [r[0] for r in con.execute("SELECT script_name FROM script_local")]
    finally:
        con.close()
    assert dropped == ["api.gaussdb.instance.list", "api.tpops.monitor.metrics"]
    assert left == ["health.overview"] and local == ["health.overview"]
