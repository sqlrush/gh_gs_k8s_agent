"""管控 API 会话(common/mgmt/session.py):开通判断、调用(原生值转字符串)、本次内缓存、覆盖账本的六种状态、
直连路径全部未开通、敏感字段兜底、按登记调整参数形状。"""
from __future__ import annotations

import datetime as dt
import json

from mgmt_fake import DATA_IP, INSTANCE_ID, PLATFORM, REG, FakeRunner, session

from common.grmp.errors import (ApiBadParams, ApiNotEnabled, ApiPlatformError, ApiRegistryInvalid, ApiTimeout,
                                ApiVersionUnsupported, GrmpError)
from common.grmp.runner import DirectRunner
from common.mgmt import MgmtSession, alarms, apis, instance_info, metric_series, storage_usage
from common.mgmt.result import OK, STATUSES

WINDOW = ("2026-12-11 09:00:00", "2026-12-11 10:00:00")


def test_call_converts_native_values_and_returns_generic_rows():
    s = session({})
    res = s.call(apis.T_ALARMS, is_active=True, is_convergence=False, limit=100, offset=0)
    assert res.ok and res.status == OK and res.api == apis.T_ALARMS
    assert s._runner.called(apis.T_ALARMS)[0] == {"is_active": "true", "is_convergence": "false", "limit": "100",
                                                   "offset": "0"}
    first = res.rows[0]
    assert first["alarm_name"] == "节点故障" and first["first_alarm_time"] == "2026-12-11 09:40:00"
    assert res.source == "TPOPS 告警结果列表" and res.fetched_at and res.raw is not None


def test_same_params_called_once_failures_not_cached():
    calls = {"n": 0}

    def flaky(typed):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ApiTimeout(apis.G_VOLUME, "管控接口调用超时(10s)", 10)
        return {"used": "1", "total": "2"}
    s = session({apis.G_VOLUME: flaky})
    first = s.call(apis.G_VOLUME, instance_id="x")
    assert first.status == "timeout" and first.rows == ()
    assert s.call(apis.G_VOLUME, instance_id="x").ok, "超时不缓存:下一次照常去取"
    assert s.call(apis.G_VOLUME, instance_id="x").ok and calls["n"] == 2, "取到的缓存:不再调"
    assert s.call(apis.G_VOLUME, instance_id="y").ok and calls["n"] == 3, "参数不同另算"


def test_direct_runner_everything_not_enabled():
    s = MgmtSession(DirectRunner(conn_name="x", registry=object(), settings=object()), DATA_IP,
                    db_clock=dt.timedelta(hours=8), registry=REG)
    assert not s.enabled(apis.T_ALARMS)
    for fn in (instance_info, alarms, storage_usage):
        res = fn(s)
        assert res.status == "not_enabled" and res.rows == ()
    cov = {c.api: c for c in s.coverage()}
    assert set(cov) == {apis.T_ALARMS, apis.G_INSTANCES, apis.G_VOLUME}, "G/T 二选一只在首选名下记一条"
    assert all(c.status == "not_enabled" for c in cov.values())
    assert apis.T_INSTANCES in cov[apis.G_INSTANCES].note, "note 点出同类接口也未开通"


def test_runner_without_run_api_is_not_enabled():
    class _SqlOnly:
        def run(self, script, values=None):
            return []
    s = MgmtSession(_SqlOnly(), DATA_IP, db_clock=dt.timedelta(hours=8), registry=REG)
    assert s.call(apis.T_ALARM_COUNTS).status == "not_enabled"


def test_coverage_six_states_with_human_notes():
    s = session({apis.T_ALARM_COUNTS: ApiPlatformError(apis.T_ALARM_COUNTS, "管控接口调用失败:HTTP 503 DBS.1 服务繁忙", 503),
                 apis.T_TOPSQL: ApiTimeout(apis.T_TOPSQL, "管控接口调用超时(10s)", 10),
                 apis.G_TASKS: ApiBadParams(apis.G_TASKS, "管控接口参数不合法:start_time 不是 EPOCH_MS")},
                enabled=set(PLATFORM) - {apis.T_OPERATIONS})
    s.call(apis.G_VOLUME, instance_id=INSTANCE_ID)
    s.call(apis.T_ALARM_COUNTS)
    s.call(apis.T_TOPSQL, instance_id=INSTANCE_ID, start_time="a", end_time="b")
    s.call(apis.G_TASKS)
    s.enabled(apis.T_OPERATIONS)
    other = session({}, data_ip="10.9.9.9")
    blocked = storage_usage(other)
    cov = {c.api: c for c in s.coverage()}
    assert [cov[a].status for a in (apis.G_VOLUME, apis.T_ALARM_COUNTS, apis.T_TOPSQL, apis.G_TASKS,
                                    apis.T_OPERATIONS)] == ["ok", "platform_error", "timeout", "bad_params",
                                                            "not_enabled"]
    assert cov[apis.T_ALARM_COUNTS].note == "平台报错:HTTP 503 DBS.1 服务繁忙"
    assert cov[apis.T_TOPSQL].note == "调用超时(10s)"
    assert cov[apis.G_TASKS].note == "参数不合法:start_time 不是 EPOCH_MS"
    assert cov[apis.T_OPERATIONS].line().startswith("TPOPS 查询操作日志(api.tpops.audit.operations):本环境未开通")
    assert blocked.status == "no_instance" and "10.9.9.9" in blocked.note
    assert {c.status for c in other.coverage()} == {"no_instance"}
    assert {c.status for c in s.coverage()} | {"no_instance"} == set(STATUSES)
    assert [c.api for c in s.unchecked()] == [apis.T_ALARM_COUNTS, apis.T_TOPSQL, apis.G_TASKS, apis.T_OPERATIONS]


def test_partial_failure_is_not_ok_and_counts_calls():
    state = {"n": 0}

    def sometimes(typed):
        state["n"] += 1
        if state["n"] == 2:
            raise ApiPlatformError(apis.G_VOLUME, "管控接口调用失败:HTTP 500 X 内部错误", 500)
        return {"used": "1", "total": "2"}
    s = session({apis.G_VOLUME: sometimes})
    for iid in ("a", "b", "c"):
        s.call(apis.G_VOLUME, instance_id=iid)
    (cov,) = s.coverage()
    assert cov.status == "platform_error" and (cov.calls, cov.failures) == (3, 1)
    assert "调了 3 次,2 次取到" in cov.note


def test_middleware_level_error_is_platform_error():
    s = session({apis.T_ALARM_COUNTS: GrmpError("调用中间件失败:连接被拒绝")})
    res = s.call(apis.T_ALARM_COUNTS)
    assert res.status == "platform_error" and "连接被拒绝" in res.note


def test_sensitive_fields_scrubbed_even_without_grmp_filter():
    leaky = {"used": "10", "total": "100", "download_url": "https://obs/x?sig=1", "token": "t"}
    s = session({apis.G_VOLUME: leaky}, grmp_filter=False)
    raw = s.call(apis.G_VOLUME, instance_id="x")
    assert all("download" not in k and "token" not in k for r in raw.rows for k in r)
    hits = storage_usage(s)
    assert hits.ok and all("download" not in k for r in hits.rows for k in r)
    inst = PLATFORM[apis.G_INSTANCES]
    leaky_inst = {**inst, "instances": [{**i, "nodes": [{**n, "password": "p", "cert": "c"} for n in i["nodes"]]}
                                        for i in inst["instances"]]}
    s2 = session({apis.G_INSTANCES: leaky_inst}, grmp_filter=False)
    rows = instance_info(s2).rows
    assert rows and not any(k in r for r in rows for k in ("password", "cert"))
    generic = s2.call(apis.G_INSTANCES, offset=0, limit=100)
    dumped = json.dumps([generic.to_dict(with_raw=True)], ensure_ascii=False)
    assert "password" not in dumped and "cert" not in dumped, "通用扁平化把节点压成一格时也不能带进敏感字段"


def test_adapt_follows_registered_param_types():
    s = session({})
    entry = REG.find(apis.T_METRIC_GROUPS)
    assert entry.param("name").type == "STRING_LIST"
    assert s.adapt(apis.T_METRIC_GROUPS, {"name": "CPUMEMORY"}) == {"name": ["CPUMEMORY"]}
    assert s.adapt(apis.G_INSPECTIONS, {"instance_name": ["a", "b"]}) == {"instance_name": "a,b"}
    assert s.adapt(apis.T_INSPECTIONS, {"instance_name": "core-db"}) == {"instance_name": ["core-db"]}


def test_window_clamped_note_reaches_result():
    s = session({})
    res = metric_series(s, "2026-12-09 10:00:00", "2026-12-11 10:00:00", metrics=["cpu_usage"])
    assert res.ok and "上限 24 小时" in res.note
    sent = s._runner.called(apis.T_METRICS)[0]
    assert int(sent["end_time"]) - int(sent["start_time"]) == 24 * 3600 * 1000


def test_max_window_falls_back_to_local_registry():
    class _NoEntry(FakeRunner):
        def api_entry(self, api):
            return None
    s = MgmtSession(_NoEntry(PLATFORM), DATA_IP, db_clock=dt.timedelta(hours=8), registry=REG)
    assert s.max_window(apis.T_METRICS) == 24 and s.max_window(apis.G_VOLUME) is None
    assert s.source("api.gaussdb.backup.policy").startswith("GaussDB 管理面 ")


def test_registry_invalid_and_platform_not_enabled_notes():
    s = session({apis.T_ALARM_COUNTS: ApiRegistryInvalid(apis.T_ALARM_COUNTS, "管控接口登记不合法:params 第 2 项缺 key"),
                 apis.G_VOLUME: ApiNotEnabled(apis.G_VOLUME, "管控接口调用失败:HTTP 501 NotImplemented 本环境未开通该接口")})
    bad = s.call(apis.T_ALARM_COUNTS)
    assert bad.status == "platform_error" and bad.note == "中间件里这条接口的登记不合法:params 第 2 项缺 key"
    off = s.call(apis.G_VOLUME, instance_id="x")
    assert off.status == "not_enabled" and off.note == "本环境未开通(平台答复:HTTP 501 NotImplemented 本环境未开通该接口)"
    assert not s.enabled(apis.G_VOLUME) and len(s._runner.called(apis.G_VOLUME)) == 1


def test_version_unsupported_note():
    s = session({apis.T_OPERATIONS: ApiVersionUnsupported(apis.T_OPERATIONS, "管控接口调用失败:HTTP 404 APIGW.0101 无此接口")})
    res = s.call(apis.T_OPERATIONS, start_time="2026-12-10T00:00:00Z", end_time="2026-12-11T00:00:00Z")
    assert res.status == "not_enabled" and res.note == "本环境未开通(现场版本不支持该接口)"
    (cov,) = s.coverage()
    assert cov.status == "not_enabled" and cov.note == "本环境未开通(现场版本不支持该接口)"
