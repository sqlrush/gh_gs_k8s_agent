"""GRMP 客户端调管控 API(v1.7.0,common/grmp/client.py invoke_api + api_call.py):按名字取 id、取值转字符串、
成功信封、四类失败、超时取登记值、全进程并发上限、id 过期重拉;直连路径一律未开通;白名单对齐把 API 记成「未开通」。

不连网:GrmpClient 子类替换 _post,接口一清单里的 cmd 用仓库里的真实登记(scripts/registry/api)生成。
"""
from __future__ import annotations

import json
import pathlib
import socket
import threading
import time

import pytest

from common.grmp import api_call, ops_cache, stale, timing
from common.grmp.api_registry import ApiRegistry
from common.grmp.client import GrmpClient, GrmpError, GrmpRunner
from common.grmp.errors import (ApiBadParams, ApiError, ApiNotEnabled, ApiPlatformError, ApiRegistryInvalid,
                                ApiTimeout, ApiVersionUnsupported, QueryError)
from common.grmp.runner import DirectRunner

REGISTRY = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "registry"
METRICS = "api.tpops.monitor.metrics"
INSTANCES = "api.gaussdb.instance.list"
DATA_IP = "192.0.2.10"
BASE_URL = "http://grmp-api-test.local:8769"


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.delenv(api_call.CONCURRENCY_ENV, raising=False)


def _detail(name: str, id_: str, timeout_s: int = None):
    entry = ApiRegistry(REGISTRY).find(name)
    rec = entry.to_record()
    spec = json.loads(rec.script_content)
    if timeout_s is not None:
        spec["limits"]["timeout_s"] = timeout_s
    return {"id": id_, "cmd_name": name, "cmd_type": "API", "cmd": json.dumps(spec, ensure_ascii=False),
            "param": [{"param_name": p.key, "data_type": p.type} for p in rec.params]}


def _ops(**timeouts):
    return [{"id": "1", "cmd_name": "health.overview", "cmd_type": "SQL", "param": []},
            _detail(METRICS, "901", timeouts.get("metrics")), _detail(INSTANCES, "902")]


def _ok(data):
    return {"status": "finished", "task_id": "grmp-1", "result": {"type": "json", "data": data}}


class _Client(GrmpClient):
    def __init__(self, handler, ops=None):
        super().__init__(base_url=BASE_URL, token="t", data_ip=DATA_IP, path_prefix="/p")
        self._handler = handler
        self._ops = ops if ops is not None else _ops()
        self.list_calls = 0
        self.payloads = []
        self.timeouts = []

    def _post(self, path, payload):
        if not path.endswith("/invoke"):
            self.list_calls += 1
            ops = self._ops() if callable(self._ops) else self._ops
            return {"code": "0", "result": {"hasNextPage": False, "list": ops}}
        self.payloads.append(payload)
        self.timeouts.append(self._call_timeout())
        return self._handler(payload)


VALUES = {"instance_id": "inst-1", "metric_names": ["cpu_usage"], "start_time": 1765411200000,
          "end_time": 1765414800000}


def test_success_returns_native_json_and_sends_strings():
    data = {"metric_infos": [{"instance_id": "inst-1", "metrics": [{"name": "cpu_usage", "timestamps": [1]}]}]}
    c = _Client(lambda p: _ok(data))
    assert c.invoke_api(METRICS, VALUES) == data
    sent = {x["param_name"]: x["param_value"] for x in c.payloads[0]["param"]}
    assert c.payloads[0]["id"] == "901" and c.payloads[0]["dataIp"] == DATA_IP
    assert sent == {"instance_id": "inst-1", "metric_names": '["cpu_usage"]', "start_time": "1765411200000",
                    "end_time": "1765414800000"}
    assert all(isinstance(v, str) for v in sent.values())


def test_success_scrubs_sensitive_keys_even_if_grmp_did_not():
    data = {"instances": [{"id": "a", "download_url": "https://x", "nodes": [{"id": "n", "password": "p"}]}]}
    got = GrmpRunner(_Client(lambda p: _ok(data))).run_api(INSTANCES, {})
    assert got == {"instances": [{"id": "a", "nodes": [{"id": "n"}]}]}


def test_not_registered_is_not_enabled_and_sends_nothing():
    c = _Client(lambda p: pytest.fail("未开通不该发接口二"))
    assert c.api_enabled(METRICS) and not c.api_enabled("api.tpops.alarm.records")
    with pytest.raises(ApiNotEnabled) as err:
        c.invoke_api("api.tpops.alarm.records", {})
    assert isinstance(err.value, GrmpError) and isinstance(err.value, QueryError)
    assert err.value.status == "not_enabled" and err.value.api == "api.tpops.alarm.records"


@pytest.mark.parametrize("msg,cls,attrs", [
    ("管控接口调用失败:HTTP 503 DBS.280001 服务繁忙", ApiPlatformError, {"status_code": 503, "error_code": "DBS.280001"}),
    ("管控接口调用失败:HTTP 404 DBS.200823 实例不存在", ApiPlatformError, {"status_code": 404}),
    ("管控接口调用超时(10s)", ApiTimeout, {"seconds": 10.0}),
    ("管控接口参数不合法:start_time 不是 EPOCH_MS", ApiBadParams, {}),
    ("通过dataIp查询不到对应高斯实例信息", ApiPlatformError, {"status_code": None}),
    ("管控接口调用失败:HTTP 501 NotImplemented 本环境未开通该接口", ApiNotEnabled, {"status": "not_enabled"}),
    ("管控接口调用失败:HTTP 501 NotImplemented 本环境未接入管控平台", ApiNotEnabled, {"status": "not_enabled"}),
    ("管控接口调用失败:HTTP 501 NotImplemented 方法未实现", ApiPlatformError, {"status_code": 501}),
    ("管控接口登记不合法:params 第 2 项缺 key", ApiRegistryInvalid, {"status": "platform_error"}),
])
def test_failed_envelope_is_classified(msg, cls, attrs):
    c = _Client(lambda p: {"status": "failed", "task_id": "grmp-2", "msg": msg})
    with pytest.raises(cls) as err:
        c.invoke_api(METRICS, VALUES)
    assert isinstance(err.value, GrmpError)
    for k, v in attrs.items():
        assert getattr(err.value, k) == v
    assert msg.split(":")[0] in str(err.value)


def test_http_error_from_grmp_is_classified_by_inner_msg():
    def handler(p):
        raise GrmpError("调用中间件失败：HTTP 502 Bad Gateway；中间件返回：管控接口调用失败:HTTP 502 APIGW.0101 网关错误")
    with pytest.raises(ApiPlatformError) as err:
        _Client(handler).invoke_api(METRICS, VALUES)
    assert err.value.status_code == 502


def test_local_timeout_is_api_timeout_and_uses_registered_timeout():
    def handler(p):
        try:
            raise socket.timeout("timed out")
        except socket.timeout as exc:
            raise GrmpError("调用中间件失败：timed out") from exc
    c = _Client(handler, _ops(metrics=7))
    with pytest.raises(ApiTimeout) as err:
        c.invoke_api(METRICS, VALUES)
    assert c.timeouts == [7 + api_call.TIMEOUT_GRACE_S], "本地等待 = 登记的 timeout_s + 余量"
    assert err.value.seconds == 7 + api_call.TIMEOUT_GRACE_S and "管控接口调用超时" in str(err.value)
    assert c._call_timeout() == c._timeout, "调完恢复对象自己的超时(SQL 不受影响)"


def test_default_timeout_when_cmd_missing():
    ops = [{"id": "9", "cmd_name": METRICS, "cmd_type": "API", "param": []}]
    c = _Client(lambda p: _ok({}), ops)
    c.invoke_api(METRICS, {"anything": "x"})          # 没有 cmd:不做本地预校验,交给中间件
    assert c.timeouts == [api_call.DEFAULT_TIMEOUT_S + api_call.TIMEOUT_GRACE_S]


@pytest.mark.parametrize("values,why", [
    ({**VALUES, "start_time": 17654112000}, "EPOCH_MS"),
    ({k: v for k, v in VALUES.items() if k != "metric_names"}, "缺少必填参数 metric_names"),
    ({**VALUES, "bogus": "1"}, "未声明参数 bogus"),
    ({**VALUES, "end_time": VALUES["start_time"] + 25 * 3600 * 1000}, "24 小时上限"),
    ({**VALUES, "start_time": 1.5}, "不受支持"),
])
def test_bad_params_are_refused_locally(values, why):
    c = _Client(lambda p: pytest.fail("参数不合法不该发请求"))
    with pytest.raises(ApiBadParams) as err:
        c.invoke_api(METRICS, values)
    assert str(err.value).startswith("管控接口参数不合法") and why in str(err.value)


def test_none_values_are_omitted():
    c = _Client(lambda p: _ok({}))
    c.invoke_api(METRICS, {**VALUES, "node_ids": None})
    assert "node_ids" not in {x["param_name"] for x in c.payloads[0]["param"]}


def test_concurrency_is_capped_per_process_and_env_overridable(monkeypatch):
    for limit, env in ((2, None), (3, "3")):
        if env:
            monkeypatch.setenv(api_call.CONCURRENCY_ENV, env)
        state = {"now": 0, "max": 0}
        lock = threading.Lock()

        def handler(p):
            with lock:
                state["now"] += 1
                state["max"] = max(state["max"], state["now"])
            time.sleep(0.15)
            with lock:
                state["now"] -= 1
            return _ok({})
        c = _Client(handler)
        threads = [threading.Thread(target=c.invoke_api, args=(METRICS, VALUES)) for _ in range(7)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert state["max"] == limit


def test_sql_calls_do_not_wait_for_api_slots():
    gate = threading.Event()

    def handler(p):
        if p["id"] == "901":
            gate.wait(5)
            return _ok({})
        return {"status": "finished", "result": {"type": "array", "data": [{"ok": "1"}]}}
    c = _Client(handler)
    busy = [threading.Thread(target=c.invoke_api, args=(METRICS, VALUES)) for _ in range(2)]
    [t.start() for t in busy]
    time.sleep(0.1)
    started = time.monotonic()
    assert c.invoke("health.overview") == [{"ok": "1"}]
    assert time.monotonic() - started < 1.0, "两个 API 名额占满时 SQL 照常走"
    gate.set()
    [t.join() for t in busy]


def test_stale_disk_cache_id_is_refreshed_once():
    state = {"ops": _ops()}
    _Client(lambda p: _ok({}), lambda: state["ops"]).list_operations()          # 写磁盘缓存(id 901)
    state["ops"] = [dict(d, id="991") if d["cmd_name"] == METRICS else d for d in _ops()]

    def handler(p):
        if p["id"] == "901":
            return {"status": "failed", "msg": "脚本 id=901 不存在。调用方应先查命令清单再取 id"}
        return _ok({"metric_infos": []})
    c = _Client(handler, lambda: state["ops"])
    assert c.invoke_api(METRICS, VALUES) == {"metric_infos": []}
    assert [p["id"] for p in c.payloads] == ["901", "991"] and c.list_calls == 1


def test_platform_404_does_not_trigger_cache_refresh():
    _Client(lambda p: _ok({})).list_operations()
    c = _Client(lambda p: {"status": "failed", "msg": "管控接口调用失败:HTTP 404 DBS.200823 实例不存在"})
    with pytest.raises(ApiPlatformError):
        c.invoke_api(METRICS, VALUES)
    assert c.list_calls == 0 and len(c.payloads) == 1


def test_not_json_result_is_platform_error():
    c = _Client(lambda p: {"status": "finished", "result": {"type": "array", "data": []}})
    with pytest.raises(ApiPlatformError, match="不是 JSON"):
        c.invoke_api(METRICS, VALUES)


def test_runner_exposes_entry_and_enabled():
    r = GrmpRunner(_Client(lambda p: _ok({}), _ops(metrics=12)))
    assert r.api_enabled(METRICS) and not r.api_enabled("api.tpops.alarm.counts")
    assert r.api_entry(METRICS).timeout_s == 12 and r.api_entry(METRICS).max_window_hours == 24
    assert r.api_entry("api.tpops.alarm.counts") is None


def test_direct_runner_treats_every_api_as_not_enabled():
    r = DirectRunner(conn_name="x", registry=object(), settings=object(), open_db=lambda *a: pytest.fail("不连库"))
    assert r.api_enabled(METRICS) is False and r.api_entry(METRICS) is None
    with pytest.raises(ApiNotEnabled, match="直连"):
        r.run_api(METRICS, VALUES)


def test_timing_log_records_api_calls(tmp_path):
    _Client(lambda p: _ok({"a": 1})).invoke_api(METRICS, VALUES)
    lines = [json.loads(x) for x in timing.log_path().read_text(encoding="utf-8").splitlines()]
    api_lines = [x for x in lines if x["kind"] == timing.API]
    assert api_lines and api_lines[-1]["script"] == METRICS and api_lines[-1]["ok"] and api_lines[-1]["bytes"] > 0
    assert "inst-1" not in json.dumps(api_lines), "耗时日志不记参数值"


# ---------------------------------------------------------------- 白名单对齐:API 是「未开通」,不是「没对齐」

def test_guard_records_not_enabled_apis_without_stale_findings():
    guard = stale.Guard(GrmpRunner(_Client(lambda p: _ok({"ok": 1}))))
    assert guard.run_api(METRICS, VALUES) == {"ok": 1}
    assert guard.api_enabled("api.tpops.alarm.counts") is False
    with pytest.raises(ApiNotEnabled):
        guard.run_api("api.tpops.alarm.records", {})
    assert guard.not_enabled == ["api.tpops.alarm.counts", "api.tpops.alarm.records"]
    assert guard.found == [] and METRICS in guard.ok


def test_guard_over_direct_runner_and_plain_runner():
    direct = stale.Guard(DirectRunner(conn_name="x", registry=object(), settings=object()))
    with pytest.raises(ApiNotEnabled):
        direct.run_api(METRICS, {})

    class _Plain:
        def run(self, script, values=None):
            return []
    plain = stale.Guard(_Plain())
    assert plain.api_enabled(METRICS) is False
    with pytest.raises(ApiError):
        plain.run_api(METRICS, {})
    assert direct.not_enabled == [METRICS] and plain.not_enabled == [METRICS]


def test_api_names_never_enter_whitelist_section_or_records(tmp_path):
    api_missing = stale.missing_finding("api.tpops.alarm.records")
    sql_missing = stale.missing_finding("health.overview")
    assert stale.section([api_missing]) == "" and stale.one_line([api_missing]) == ""
    assert "api.tpops" not in stale.section([api_missing, sql_missing])
    stale.remember("10.0.0.9", [api_missing, sql_missing])
    assert [f.script for f in stale.recall("10.0.0.9")] == ["health.overview"]


def test_not_enabled_line_for_login_and_selfcheck():
    listed = ["health.overview", METRICS]
    wanted = [METRICS, "api.tpops.alarm.records", "api.gaussdb.task.list", "health.overview"]
    missing = stale.not_enabled_apis(listed, wanted)
    assert missing == ["api.gaussdb.task.list", "api.tpops.alarm.records"]
    line = stale.api_line(missing)
    assert "未开通 2 条" in line and "查不了的部分" in line and "scripts-align" not in line
    assert stale.api_line([]) == ""


def test_ops_cache_keeps_api_entries_with_cmd(tmp_path):
    c = _Client(lambda p: _ok({}))
    c.list_operations()
    cached = ops_cache.load(BASE_URL, "", c.list_path, DATA_IP)
    assert {d["cmd_name"] for d in cached} >= {METRICS, INSTANCES}
    c2 = _Client(lambda p: _ok({}))
    assert c2.api_entry(METRICS).max_window_hours == 24 and c2.list_calls == 0, "磁盘缓存里的 cmd 能还原登记"


def test_registry_invalid_is_platform_side_not_caller_params():
    err = api_call.classify("api.x", "管控接口登记不合法:params 第 2 项缺 key")
    assert isinstance(err, ApiPlatformError) and not isinstance(err, ApiBadParams)
    assert api_call.TYPE_JSON == "json"


NEW_API = "api.tpops.audit.operations"          # 登记 description 标了「现场版本不支持时按未开通处理」


@pytest.mark.parametrize("api,msg,cls", [
    (NEW_API, "管控接口调用失败:HTTP 404 APIGW.0101 The API does not exist or has not been published", ApiVersionUnsupported),
    (NEW_API, "管控接口调用失败:HTTP 404 Not Found", ApiVersionUnsupported),
    (NEW_API, "管控接口调用失败:HTTP 404 DBS.200002 实例不存在。", ApiPlatformError),
    (NEW_API, "管控接口调用失败:HTTP 404 DBS.209999 实例不存在", ApiPlatformError),
    (NEW_API, "管控接口调用失败:HTTP 400 DBS.280110 参数错误", ApiPlatformError),
    # 查无记录的业务 404 不是接口不存在:新版接口查不到记录不能被读成未开通
    (NEW_API, "管控接口调用失败:HTTP 404 DBS.280011 资源不存在。", ApiPlatformError),
    (NEW_API, "管控接口调用失败:HTTP 404 DBS.200543 任务不存在", ApiPlatformError),
    (NEW_API, "管控接口调用失败:HTTP 404 dbs.123456", ApiPlatformError),
    (NEW_API, "管控接口调用失败:HTTP 404 记录不存在", ApiPlatformError),
    (NEW_API, "管控接口调用失败:HTTP 404 巡检记录不存在", ApiPlatformError),
    # 说的是接口本身不存在:仍归现场版本不支持
    (NEW_API, "管控接口调用失败:HTTP 404 接口不存在", ApiVersionUnsupported),
    (NEW_API, "管控接口调用失败:HTTP 404 APIGW.0101 API不存在或未发布", ApiVersionUnsupported),
    (NEW_API, "管控接口调用失败:HTTP 404 请求的URL不存在", ApiVersionUnsupported),
    (METRICS, "管控接口调用失败:HTTP 404 APIGW.0101 The API does not exist or has not been published", ApiPlatformError),
])
def test_new_version_api_404_is_not_enabled_only_when_the_api_itself_is_missing(api, msg, cls):
    err = api_call.classify(api, msg)
    assert type(err) is cls
    assert isinstance(err, ApiNotEnabled) == (cls is ApiVersionUnsupported)
    assert err.status == ("not_enabled" if cls is ApiVersionUnsupported else "platform_error")


def test_new_version_marker_matches_registry_descriptions():
    reg = ApiRegistry(REGISTRY)
    flagged = {e.name for e in reg.entries() if api_call.NEW_VERSION_MARKER in e.description}
    assert len(flagged) == 10 and NEW_API in flagged and METRICS not in flagged
    assert api_call.is_new_version(NEW_API) and not api_call.is_new_version(METRICS)


def test_unreadable_registry_keeps_404_as_platform_error_with_reason(tmp_path, monkeypatch):
    broken = tmp_path / "registry"
    (broken / "api" / "tpops").mkdir(parents=True)
    (broken / "api" / "tpops" / "bad.yaml").write_text("name: [", encoding="utf-8")
    monkeypatch.setenv("GRMP_REGISTRY", str(broken))
    err = api_call.classify(NEW_API, "管控接口调用失败:HTTP 404 Not Found")
    assert type(err) is ApiPlatformError and "判断不了是否新版接口" in str(err)


def test_new_version_404_through_client_envelope():
    c = _Client(lambda p: {"status": "failed", "task_id": "grmp-9",
                           "msg": "管控接口调用失败:HTTP 404 APIGW.0101 The API does not exist"},
                ops=_ops() + [_detail(NEW_API, "903")])
    with pytest.raises(ApiVersionUnsupported) as err:
        c.invoke_api(NEW_API, {})
    assert isinstance(err.value, ApiNotEnabled) and isinstance(err.value, GrmpError)
