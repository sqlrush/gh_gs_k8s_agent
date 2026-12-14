"""高层函数的扁平化(一):对象与现象 —— 组件、主机、主备平衡、空间、容灾、告警、告警数量、监控指标分组与曲线。
响应样例照 catalog 的 response_fields 造(tests/mgmt_fake.py),参数名每次都按真实登记校验。"""
from __future__ import annotations

from mgmt_fake import INSTANCE_ID, PLATFORM, ms, session

from common.grmp.errors import ApiPlatformError
from common.mgmt import (alarm_counts, alarms, apis, components, dr_status, ha_balance, hosts, metric_groups,
                         metric_series, storage_usage)

W = ("2026-12-11 09:00:00", "2026-12-11 10:00:00")


def test_components_gaussdb_shape():
    s = session({})
    res = components(s)
    assert res.ok and res.api == apis.G_COMPONENTS
    by_id = {r["component_id"]: r for r in res.rows}
    assert set(by_id) == {"dn_6001", "cm_1", "dn_6002"}
    assert by_id["dn_6002"] == {"node_id": "n2", "node_name": "core-db_node_2", "node_status": "FAULT",
                                "availability_zone": "az1", "component_id": "dn_6002", "component_type": "DN",
                                "role": "standby", "raw_role": "slave", "component_status": "Down",
                                "detail": "Disconnected"}
    assert s._runner.called(apis.G_COMPONENTS)[0]["instance_id"] == INSTANCE_ID


def test_components_tpops_top_level_array():
    s = session({}, enabled=set(PLATFORM) - {apis.G_COMPONENTS})
    res = components(s)
    assert res.ok and res.api == apis.T_COMPONENTS and res.source.startswith("TPOPS ")
    assert [(r["node_name"], r["component_id"], r["role"]) for r in res.rows] == [
        ("host-a", "dn_6001", "primary"), ("host-b", "dn_6002", "standby")]


def test_hosts_filtered_to_instance_nodes():
    s = session({}, enabled=set(PLATFORM) - {apis.G_COMPONENTS})
    res = hosts(s)
    assert res.ok and [r["host_name"] for r in res.rows] == ["host-a", "host-b"]
    a = res.rows[0]
    assert a == {"host_id": "h1", "host_name": "host-a", "node_id": None, "data_ip": None, "data_center_id": "dc1",
                 "type": "BMS", "os_version": "EulerOS 2.0", "vcpus": 64, "mem": 256, "status": "使用中",
                 "related": True}
    assert res.rows[1]["mem"] == "256GB", "单位不明的原值不硬转"
    assert "平台返回 3 条" in res.note


def _doc_host(hid, name, **kw):
    """文档形状的主机(TPOPS §4.9.1):自带 instance_id、node_id、ip.data_ip。"""
    ip = {"manage_ip": kw.pop("manage_ip", None), "data_ip": kw.pop("data_ip", None)}
    return {"id": hid, "name": name, "data_center_id": "dc1", "type": "BMS", "spec": {"vcpus": 8, "mem": 64},
            "status": "使用中", "ip": ip, **kw}


DOC_HOSTS = {"total_count": 4, "hosts": [
    _doc_host("h1", "core-db_gaussdbv5dn1_0", instance_id=INSTANCE_ID, node_id="n1", data_ip="10.0.0.9"),
    _doc_host("h2", "core-db_gaussdbv5dn2_0", node_id="n2"),                      # 只有节点 id 对得上
    _doc_host("h3", "spare-07", data_ip="10.0.0.10", manage_ip="192.0.2.7"),     # 只有数据 IP 对得上
    _doc_host("h4", "other_root_0", instance_id="other-in14", node_id="o1", data_ip="10.0.0.5",
              manage_ip="10.0.0.9")]}                                            # 别的实例(管理 IP 碰巧相同也不算)


def test_hosts_gaussdb_first_matches_by_documented_fields():
    s = session({apis.T_HOSTS: DOC_HOSTS})            # G 优先:实例列表的节点没有主机名
    res = hosts(s)
    assert res.ok and [r["host_id"] for r in res.rows] == ["h1", "h2", "h3"] and all(r["related"] for r in res.rows)
    assert res.rows[0]["node_id"] == "n1" and res.rows[0]["data_ip"] == "10.0.0.9" and res.rows[0]["mem"] == 64
    assert s._runner.called(apis.G_COMPONENTS) == [], "主机自带字段对上了,不再多调组件接口"
    assert "平台返回 4 条" in res.note


def test_hosts_unmatched_lists_some_with_note():
    s = session({})                                   # GaussDB 组件接口没有主机名:对不上
    res = hosts(s)
    assert res.ok and len(res.rows) == 3 and not any(r["related"] for r in res.rows)
    assert "对不上" in res.note
    assert len(s._runner.called(apis.G_COMPONENTS)) == 1, "自带字段对不上时才按组件主机名再对一次"


def test_ha_balance_and_storage_usage():
    s = session({})
    assert ha_balance(s).rows == ({"instance_id": INSTANCE_ID, "balanced": False},)
    s2 = session({apis.G_HA_BALANCE: {"balanced": "true"}})
    assert ha_balance(s2).rows[0]["balanced"] is True
    vol = storage_usage(s)
    assert vol.rows == ({"instance_id": INSTANCE_ID, "used_gb": 820.5, "total_gb": 1000, "used_pct": 82.05},)
    empty = storage_usage(session({apis.G_VOLUME: {"used": "1", "total": "0"}}))
    assert empty.rows[0]["used_pct"] is None


def test_dr_status_gaussdb_and_tpops():
    s = session({})
    res = dr_status(s)
    assert res.ok and res.rows[0]["rpo"] == 2 and res.rows[0]["rto_threshold"] == 600
    assert res.rows[0]["failover_progress"] == "0%" and res.rows[0]["status"] == "Normal"
    assert s._runner.called(apis.G_DR)[0] == {"instance_id": INSTANCE_ID, "disaster_type": "stream"}
    t = session({}, enabled=set(PLATFORM) - {apis.G_DR})
    tres = dr_status(t, synchronization_id="sync-1")
    assert tres.api == apis.T_DR and tres.rows[0]["rpo"] == 3 and tres.rows[0]["rpo_threshold"] is None
    assert t._runner.called(apis.T_DR)[0]["synchronization_id"] == "sync-1"


def test_dr_not_configured_is_platform_error():
    s = session({apis.G_DR: ApiPlatformError(apis.G_DR, "管控接口调用失败:HTTP 400 DBS.280110 实例未配置容灾", 400)})
    res = dr_status(s)
    assert res.status == "platform_error" and "未配置容灾" in res.note and res.rows == ()


def test_alarms_filtered_by_instance_and_window_active_first():
    s = session({})
    res = alarms(s, *W)
    assert res.ok and res.source == "TPOPS 告警结果列表"
    assert [(r["alarm_id"], r["active"]) for r in res.rows] == [("a1", True), ("a2", False)]
    a1, a2 = res.rows
    assert a1["first_alarm_time"] == "2026-12-11 09:40:00" and a1["last_alarm_time"] == "2026-12-11 09:44:00"
    assert a1["severity"] == "critical" and a1["node_id"] == "n2"
    assert a2["first_alarm_time"] == "2026-12-11 08:57:00" and a2["last_alarm_time"] == "2026-12-11 09:15:00"
    assert "另有 1 条告警不属于本实例" in res.note
    sent = s._runner.called(apis.T_ALARMS)
    assert [c["is_active"] for c in sent] == ["true", "false"] and all(c["is_convergence"] == "false" for c in sent)


def test_alarms_active_only_and_history_failure():
    s = session({})
    assert [r["alarm_id"] for r in alarms(s, *W, active_only=True).rows] == ["a1"]

    def half(typed):
        if not typed["is_active"]:
            raise ApiPlatformError(apis.T_ALARMS, "管控接口调用失败:HTTP 500 ALM.1 内部错误", 500)
        return PLATFORM[apis.T_ALARMS](typed)
    s2 = session({apis.T_ALARMS: half})
    res = alarms(s2, *W)
    assert res.ok and [r["alarm_id"] for r in res.rows] == ["a1"] and "历史告警没取到" in res.note
    (cov,) = [c for c in s2.coverage() if c.api == apis.T_ALARMS]
    assert cov.status == "platform_error" and "2 次,1 次取到" in cov.note


def test_alarm_counts_tolerates_key_variants():
    res = alarm_counts(session({}))
    assert res.rows == ({"scope": "system", "severity": "critical", "count": 0},
                        {"scope": "system", "severity": "major", "count": 2},
                        {"scope": "instance", "severity": "critical", "count": 1})


def test_metric_groups():
    s = session({})
    res = metric_groups(s)
    assert res.rows[0] == {"group": "CPUMEMORY", "metric": "cpu_usage", "unit": "%"} and len(res.rows) == 3
    assert s._runner.called(apis.T_METRIC_GROUPS)[0]["name"].startswith('["CPUMEMORY"')


def test_metric_series_series_keyed_by_node_ip():
    s = session({})
    res = metric_series(s, *W, metrics=["cpu_usage"], node="primary")
    sent = s._runner.called(apis.T_METRICS)[0]
    assert sent["node_ids"] == '["n1"]' and sent["metric_names"] == '["cpu_usage"]'
    assert int(sent["start_time"]) == ms(W[0]) and int(sent["end_time"]) == ms(W[1])
    assert res.ok and res.rows == (
        {"metric": "cpu_usage", "node_id": "n1", "node_role": "primary", "node_ip": "10.0.0.9", "interval_s": 60,
         "dimension": None, "time": "2026-12-11 09:00:00", "value": 10.5},
        {"metric": "cpu_usage", "node_id": "n1", "node_role": "primary", "node_ip": "10.0.0.9", "interval_s": 60,
         "dimension": None, "time": "2026-12-11 09:01:00", "value": 93.0})


def test_metric_series_joined_node_ids_split_by_ip_and_bad_params():
    s = session({})
    res = metric_series(s, *W, metrics=["cpu_usage", "mem_usage"])
    assert "node_ids" not in s._runner.called(apis.T_METRICS)[0], "不给节点:查实例全部节点"
    assert len(res.rows) == 8 and res.note == ""
    assert {(r["metric"], r["node_id"], r["node_role"], r["node_ip"]) for r in res.rows} == {
        (m, n, role, ip) for m in ("cpu_usage", "mem_usage")
        for n, role, ip in (("n1", "primary", "10.0.0.9"), ("n2", "standby", "10.0.0.10"))}
    standby = [r["value"] for r in res.rows if r["node_id"] == "n2" and r["metric"] == "cpu_usage"]
    assert standby == [12, None], "宕机时段平台给 null,值为 None"
    assert metric_series(s, *W).status == "bad_params"
    assert metric_series(s, *W, metrics=["cpu_usage"], node="dn_9").status == "bad_params"
    assert metric_series(s, "2026-12-11 10:00:00", "2026-12-11 09:00:00", metrics=["x"]).status == "bad_params"


def test_metric_series_unknown_keys_not_guessed():
    def odd(typed):
        t0 = typed["start_time"]
        return {"metric_infos": [{"metrics": [
            {"name": "cpu_usage", "node_id": "n1,n2", "series": {"10.9.9.9": [1], "avg": [2]}, "timestamps": [t0]},
            {"name": "mem_usage", "node_id": "n2", "series": {"avg": [3], "max": [4]}, "timestamps": [t0]}]}]}
    res = metric_series(session({apis.T_METRICS: odd}), *W, metrics=["cpu_usage", "mem_usage"])
    got = {(r["metric"], r["node_id"], r["node_ip"], r["dimension"], r["value"]) for r in res.rows}
    assert got == {("cpu_usage", None, "10.9.9.9", None, 1), ("cpu_usage", None, None, "avg", 2),
                   ("mem_usage", "n2", None, "avg", 3), ("mem_usage", "n2", None, "max", 4)}
    assert "10.9.9.9" in res.note and "avg" in res.note and "对不上本实例节点的 IP" in res.note


def test_metric_series_seconds_timestamps_and_empty():
    def secs(typed):
        t0 = typed["start_time"] // 1000
        return {"metric_infos": [{"metrics": [{"name": "cpu_usage", "node_id": "n1", "series": [1, 2],
                                               "timestamps": [t0, t0 + 60]}]}]}
    res = metric_series(session({apis.T_METRICS: secs}), *W, metrics=["cpu_usage"])
    assert [(r["time"], r["value"], r["dimension"]) for r in res.rows] == [
        ("2026-12-11 09:00:00", 1, None), ("2026-12-11 09:01:00", 2, None)]
    empty = metric_series(session({apis.T_METRICS: {"metric_infos": []}}), *W, metrics=["cpu_usage"])
    assert empty.ok and empty.rows == () and "没有这些指标的数据" in empty.note
