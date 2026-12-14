"""按 dataIp 认实例(common/mgmt/instance.py):private_ips / 节点 IP 两种命中、主备角色、匹配不到 no_instance、
G 未开通才用 T、G 报错不换平台、翻页、会话内只定位一次、依赖实例的接口被挡住时记 no_instance。"""
from __future__ import annotations

import copy

from mgmt_fake import DATA_IP, INSTANCE_ID, PLATFORM, session

from common.grmp.errors import ApiNotEnabled, ApiTimeout
from common.mgmt import apis, components, instance_info, locate, storage_usage
from common.mgmt.instance import match, norm_role


def test_match_by_private_ips_with_primary_and_standby():
    s = session({})
    res = instance_info(s)
    assert res.ok and res.api == apis.G_INSTANCES and res.source == "GaussDB 管理面 查询数据库实例列表"
    rows = {r["node_id"]: r for r in res.rows}
    assert set(rows) == {"n1", "n2"}
    assert rows["n1"]["role"] == "primary" and rows["n1"]["is_target"] is True
    assert rows["n2"]["role"] == "standby" and rows["n2"]["is_target"] is False
    assert {r["instance_id"] for r in res.rows} == {INSTANCE_ID}
    first = res.rows[0]
    assert first["version"] == "V2.0-3.2" and first["kernel_version"] == "505.1.0.SPC0100"
    assert first["matched_by"] == "private_ips" and first["port"] == 8000
    info = locate(s).info
    assert info.node_ids("primary") == ("n1",) and info.node_ids("standby") == ("n2",)
    assert info.node_ids("10.0.0.10") == ("n2",) and info.primary_node() == "n1" and info.config_id == "", "实例列表不给模板 id"


def test_match_by_node_ip_when_standby_ip_given():
    s = session({}, data_ip="10.0.0.10")
    res = instance_info(s)
    assert res.ok and {r["matched_by"] for r in res.rows} == {"node_ip"}
    assert [r["node_id"] for r in res.rows if r["is_target"]] == ["n2"]


def test_node_ip_key_variants():
    inst = {"id": "x", "nodes": [{"id": "a", "private_ips": ["1.1.1.1", "2.2.2.2"]}, {"id": "b", "data_ip": "3.3.3.3"}]}
    for ip in ("2.2.2.2", "3.3.3.3"):
        found, how = match([inst], ip)
        assert found is inst and how == "node_ip"
    assert match([inst], "9.9.9.9") == (None, "")
    assert match([inst], "") == (None, "")


def test_role_normalisation():
    assert [norm_role(x) for x in ("master", "Primary", "slave", "Standby", "cascade_standby", "logger", None)] == \
        ["primary", "primary", "standby", "standby", "standby", "logger", ""]


def test_no_match_is_no_instance_and_blocks_dependents():
    s = session({}, data_ip="10.9.9.9")
    res = instance_info(s)
    assert res.status == "no_instance" and res.rows == () and "10.9.9.9" in res.note and "看了 2 个实例" in res.note
    dep = components(s)
    assert dep.status == "no_instance" and "定位不到本实例" in dep.note
    assert not s._runner.called(apis.G_COMPONENTS), "定位不到实例时不调依赖接口"
    cov = {c.api: c.status for c in s.coverage()}
    assert cov == {apis.G_INSTANCES: "no_instance", apis.G_COMPONENTS: "no_instance"}


def test_fallback_to_tpops_only_when_gaussdb_not_enabled():
    s = session({}, enabled=set(PLATFORM) - {apis.G_INSTANCES})
    res = instance_info(s)
    assert res.ok and res.api == apis.T_INSTANCES and res.source.startswith("TPOPS ")
    assert all(c.api != apis.G_INSTANCES for c in s.coverage()), "T 取到了,G 不进「查不了的部分」"

    failing = session({apis.G_INSTANCES: ApiTimeout(apis.G_INSTANCES, "管控接口调用超时(10s)", 10)})
    res2 = instance_info(failing)
    assert res2.status == "timeout" and not failing._runner.called(apis.T_INSTANCES), "G 报错不换平台"
    assert storage_usage(failing).status == "no_instance"


def test_paging_until_found():
    others = [{"id": "o%d" % i, "private_ips": ["10.1.%d.%d" % (i // 250, i % 250)]} for i in range(150)]
    mine = copy.deepcopy(PLATFORM[apis.G_INSTANCES]["instances"][1])
    everything = others + [mine]

    def paged(typed):
        start = typed.get("offset", 0)
        return {"total_count": len(everything), "instances": everything[start:start + typed.get("limit", 100)]}
    s = session({apis.G_INSTANCES: paged})
    assert locate(s).info.instance_id == INSTANCE_ID
    assert [c["offset"] for c in s._runner.called(apis.G_INSTANCES)] == ["0", "100"]


def test_located_once_per_session():
    s = session({})
    instance_info(s)
    components(s)
    storage_usage(s)
    instance_info(s)
    assert len(s._runner.called(apis.G_INSTANCES)) == 1
    assert [c for c in s.coverage() if c.api == apis.G_INSTANCES][0].calls == 1


def test_missing_data_ip():
    s = session({}, data_ip="")
    assert instance_info(s).status == "no_instance" and "dataIp" in instance_info(s).note
    assert DATA_IP


def _joined_ips_list(typed):
    """回放实例列表的形状:实例级 private_ips 只有一个元素,用「 / 」拼了全部节点 IP;节点带 name、data_ip、private_ip。"""
    nodes = [{"id": "a" * 32 + "no14", "name": "dn_6001", "role": "master", "status": "ACTIVE",
              "data_ip": "10.0.0.9", "private_ip": "10.0.0.9", "hostname": "host-a"},
             {"id": "b" * 32 + "no14", "name": "dn_6002", "role": "slave", "status": "ACTIVE",
              "data_ip": "10.0.0.10", "private_ip": "10.0.0.10", "hostname": "host-b"},
             {"id": "c" * 32 + "no14", "name": "dn_6003", "role": "slave", "status": "ACTIVE",
              "data_ip": "10.0.0.11", "private_ip": "10.0.0.11", "hostname": "host-c"}]
    return {"total_count": 1, "instances": [{"id": "d" * 32 + "in14", "name": "gauss-core", "status": "ACTIVE",
                                             "port": 8000, "type": "Ha", "datastore": {"type": "GaussDB"},
                                             "private_ips": ["10.0.0.9 / 10.0.0.10 / 10.0.0.11"], "nodes": nodes}]}


def test_private_ips_joined_in_one_element_and_data_ip_on_nodes():
    s = session({apis.G_INSTANCES: _joined_ips_list}, data_ip="10.0.0.10")
    res = instance_info(s)
    assert res.ok and {r["matched_by"] for r in res.rows} == {"private_ips"}
    assert [r["node_name"] for r in res.rows if r["is_target"]] == ["dn_6002"]
    assert res.rows[0]["private_ips"] == "10.0.0.9, 10.0.0.10, 10.0.0.11"
    info = locate(s).info
    assert info.node_ids("primary") == ("a" * 32 + "no14",) and info.node_ids("dn_6003") == ("c" * 32 + "no14",)
    assert [n.host for n in info.nodes] == ["host-a", "host-b", "host-c"]
    assert match(_joined_ips_list({})["instances"], "10.0.0.1") == (None, ""), "拆开后精确比,不做子串匹配"


def test_platform_says_not_enabled_falls_back_to_tpops():
    off = ApiNotEnabled(apis.G_INSTANCES, "管控接口调用失败:HTTP 501 NotImplemented 本环境未开通该接口")
    s = session({apis.G_INSTANCES: off})
    res = instance_info(s)
    assert res.ok and res.api == apis.T_INSTANCES, "平台答复未开通(501)与清单里没有同等对待:换 TPOPS"
    assert all(c.api != apis.G_INSTANCES for c in s.coverage())
    assert not s.enabled(apis.G_INSTANCES), "本次会话内记住它没开通"

    both = session({apis.G_INSTANCES: off,
                    apis.T_INSTANCES: ApiNotEnabled(apis.T_INSTANCES, "管控接口调用失败:HTTP 501 NotImplemented 本环境未接入管控平台")})
    res2 = instance_info(both)
    assert res2.status == "not_enabled" and "平台答复" in res2.note and "未接入" in res2.note
