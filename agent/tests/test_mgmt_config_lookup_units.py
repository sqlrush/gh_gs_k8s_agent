"""参数模板 id 自动查找(common/mgmt/config_lookup.py):实例列表不给 configuration_id 时,先按「实例名-params」在模板列表里找,
再看自定义模板的应用记录;找不到按卡住那一步的状态降级,note 写明查了什么。"""
from __future__ import annotations

from mgmt_fake import INSTANCE_ID, PLATFORM, session

from common.grmp.errors import ApiTimeout
from common.mgmt import apis, param_history
from common.mgmt.config_lookup import find
from common.mgmt.instance import locate

END = "2026-12-11 10:00:00"
NO_NAME_MATCH = {"configurations": [{"id": "cfg-default", "name": "Default-GaussDB-V5", "user_defined": False},
                                    {"id": "cfg-a", "name": "tpl-a", "user_defined": True},
                                    {"id": "cfg-b", "name": "tpl-b", "user_defined": True}]}


def _applied(by_config):
    return lambda typed: {"histories": by_config.get(typed["config_id"], [])}


def test_configuration_id_in_instance_list_wins():
    inst = PLATFORM[apis.G_INSTANCES]
    with_cfg = {**inst, "instances": [{**i, "configuration_id": "cfg-x"} for i in inst["instances"]]}
    s = session({apis.G_INSTANCES: with_cfg})
    res = param_history(s, end=END)
    assert res.ok and s._runner.called(apis.G_PARAM_HISTORY)[0]["config_id"] == "cfg-x"
    assert not s._runner.called(apis.G_CONFIG_TEMPLATES) and "实例列表的 configuration_id" in res.note


def test_found_by_template_name_once_per_session():
    s = session({})
    info = locate(s).info
    ref = find(s, info)
    assert (ref.config_id, ref.how) == ("cfg-1", "参数模板列表里名为 core-db-params 的模板")
    param_history(s, end=END)
    assert len(s._runner.called(apis.G_CONFIG_TEMPLATES)) == 1 and not s._runner.called(apis.G_CONFIG_APPLIED)
    assert s._runner.called(apis.G_CONFIG_TEMPLATES)[0] == {"offset": "0", "limit": "100"}


def test_found_by_latest_successful_application():
    applied = {"cfg-a": [{"instance_id": INSTANCE_ID, "instance_name": "core-db", "apply_result": "SUCCESS",
                          "applied_at": "2026-06-01T10:00:00+0800"}],
               "cfg-b": [{"instance_id": INSTANCE_ID, "apply_result": "SUCCESS", "applied_at": "2026-12-01T10:00:00+0800"},
                         {"instance_id": "other-in14", "apply_result": "SUCCESS", "applied_at": "2026-12-10T10:00:00+0800"}]}
    s = session({apis.G_CONFIG_TEMPLATES: NO_NAME_MATCH, apis.G_CONFIG_APPLIED: _applied(applied)})
    res = param_history(s, end=END)
    assert res.ok and s._runner.called(apis.G_PARAM_HISTORY)[0]["config_id"] == "cfg-b", "取最近一次应用到本实例的"
    assert [c["config_id"] for c in s._runner.called(apis.G_CONFIG_APPLIED)] == ["cfg-a", "cfg-b"], "默认模板不查"
    assert "模板应用记录(最近一次应用到本实例:2026-12-01 10:00:00)" in res.note


def test_failed_application_does_not_count():
    applied = {"cfg-a": [{"instance_id": INSTANCE_ID, "apply_result": "FAILED", "applied_at": "2026-12-01T10:00:00+0800"}]}
    s = session({apis.G_CONFIG_TEMPLATES: NO_NAME_MATCH, apis.G_CONFIG_APPLIED: _applied(applied)})
    res = param_history(s, end=END)
    assert res.status == "bad_params" and res.rows == () and not s._runner.called(apis.G_PARAM_HISTORY)
    assert "没有名为 core-db-params 的模板" in res.note and "看了 2 个自定义模板的应用记录" in res.note


def test_degrades_with_blocking_status():
    off = session({}, enabled=set(PLATFORM) - {apis.G_CONFIG_TEMPLATES})
    res = param_history(off, end=END)
    assert res.status == "not_enabled" and "参数模板列表接口" in res.note and "参数修改历史这次没查" in res.note
    slow = session({apis.G_CONFIG_TEMPLATES: ApiTimeout(apis.G_CONFIG_TEMPLATES, "管控接口调用超时(10s)", 10)})
    res2 = param_history(slow, end=END)
    assert res2.status == "timeout" and "查参数模板列表没成功(调用超时(10s))" in res2.note
    cov = {c.api: c.status for c in slow.coverage()}
    assert cov == {apis.G_INSTANCES: "ok", apis.G_PARAM_HISTORY: "timeout"}, "辅助接口不单独记账,由参数修改历史记一笔"
    no_applied = session({apis.G_CONFIG_TEMPLATES: NO_NAME_MATCH}, enabled=set(PLATFORM) - {apis.G_CONFIG_APPLIED})
    assert param_history(no_applied, end=END).status == "not_enabled"
    only_default = session({apis.G_CONFIG_TEMPLATES: {"configurations": NO_NAME_MATCH["configurations"][:1]}})
    res3 = param_history(only_default, end=END)
    assert res3.status == "bad_params" and "也没有自定义模板" in res3.note


def test_templates_paged():
    many = [{"id": "t%d" % i, "name": "x%d" % i, "user_defined": True} for i in range(100)]
    pages = {0: many, 100: [{"id": "cfg-1", "name": "core-db-params", "user_defined": True}]}
    s = session({apis.G_CONFIG_TEMPLATES: lambda typed: {"configurations": pages.get(typed.get("offset", 0), [])}})
    assert find(s, locate(s).info).config_id == "cfg-1"
    assert [c["offset"] for c in s._runner.called(apis.G_CONFIG_TEMPLATES)] == ["0", "100"]


def test_auxiliary_failure_not_counted_when_another_path_found_id():
    def flaky(typed):
        if typed["config_id"] == "cfg-a":
            raise ApiTimeout(apis.G_CONFIG_APPLIED, "管控接口调用超时(10s)", 10)
        return {"histories": [{"instance_id": INSTANCE_ID, "apply_result": "SUCCESS",
                               "applied_at": "2026-12-01T10:00:00+0800"}]}
    s = session({apis.G_CONFIG_TEMPLATES: NO_NAME_MATCH, apis.G_CONFIG_APPLIED: flaky})
    res = param_history(s, end=END)
    assert res.ok and s._runner.called(apis.G_PARAM_HISTORY)[0]["config_id"] == "cfg-b"
    assert [c.api for c in s.unchecked()] == [], "cfg-a 的应用记录超时,但 id 已从别的路径拿到:不算没查成"
    assert {c.api for c in s.coverage()} == {apis.G_INSTANCES, apis.G_PARAM_HISTORY}


def test_all_paths_failed_recorded_once_under_param_history():
    s = session({apis.G_CONFIG_TEMPLATES: NO_NAME_MATCH,
                 apis.G_CONFIG_APPLIED: ApiTimeout(apis.G_CONFIG_APPLIED, "管控接口调用超时(10s)", 10)})
    res = param_history(s, end=END)
    assert res.status == "timeout" and "查模板应用记录没成功" in res.note
    assert [(c.api, c.status) for c in s.unchecked()] == [(apis.G_PARAM_HISTORY, "timeout")]
