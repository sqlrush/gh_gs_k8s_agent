"""grmp_mock 接口一清单的参数按规范回(2026-12-17 GRMP 规范审计 R2):param 只留 OperationParam 的四个字段,
任何来源的条目(基础库、额外条目组、管控 API、业务库路由参数 dbName)都不带说明;
我方条目的参数说明由产品从本地登记读取,不受影响,现场条目在产品侧说明为空。"""
import json
import pathlib
import sys

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.grmp import client as gc  # noqa: E402
from common.grmp.api_entry import parse_entry  # noqa: E402
from common.grmp.placeholder import ParamDef  # noqa: E402
from common.grmp.script import ScriptRecord  # noqa: E402
from common.grmp.settings import Settings  # noqa: E402
from common.wl import catalog as cat, settings as wlsettings  # noqa: E402
from common.wl.localdefs import LocalDef, LocalParam  # noqa: E402
from grmp_middleware.grmp_mock import api_invoke, server, wl_catalog as wc  # noqa: E402
from grmp_middleware.grmp_mock.instances import InstanceMap  # noqa: E402
from grmp_middleware.grmp_mock.store import ScriptStore  # noqa: E402

TOKEN = "f" * 32
PROJECT = "0123456789abcdef0123456789abcdef"
DATA_IP = "10.0.0.9"
OURS_SQL = "SELECT pid, query FROM pg_stat_activity LIMIT {{limit}}"
OURS_NOTE = "返回行数上限(1–1000)"
BIZ_SQL = "EXPLAIN {{sql}}"
BIZ_NOTE = "要看执行计划的语句"
GROUP = """group: g
entries:
  - {id: "527", name: 查看慢 sql, cmd: "select {{n}} as n",
     params: [{key: n, type: INTEGER, description: 运行超过多少秒}]}
  - {id: "601", name: 库内对象数, database_type: appbusiness, cmd: "select count(*) from pg_class where relkind = '{{k}}'",
     params: [{key: k, type: STRING, description: 对象类别}]}
"""
API_RAW = {
    "name": "api.gaussdb.instance.list", "kind": "api", "product": "gaussdb", "method": "GET",
    "path": "/gaussdb/v3.3/{project_id}/instances", "readonly": True, "title": "查询数据库实例列表(v3.3)",
    "params": [{"key": "id", "type": "STRING", "in": "query", "required": False, "description": "实例编号"},
               {"key": "limit", "type": "INTEGER", "in": "query", "required": False}],
    "fixed": {"datastore_type": "GaussDB"},
    "response": {"keep": ["total_count", "instances"], "drop": []},
    "limits": {"timeout_s": 3},
}
LOCAL = {
    "health.activity_top": LocalDef("health.activity_top", OURS_SQL, "health", "活跃会话",
                                    params=(LocalParam("limit", "INTEGER", OURS_NOTE),)),
    "sqltune.plan_text": LocalDef("sqltune.plan_text", BIZ_SQL, "sqltune", "执行计划",
                                  params=(LocalParam("sql", "STRING", BIZ_NOTE),), database_type="appbusiness"),
}


def _app(tmp_path):
    store = ScriptStore(tmp_path / "wl.db")
    store.register(ScriptRecord(script_name="health.activity_top", script_content=OURS_SQL,
                                params=(ParamDef("limit", "INTEGER", OURS_NOTE),)))
    store.register(ScriptRecord(script_name="sqltune.plan_text", script_content=BIZ_SQL, database_type="appbusiness",
                                params=(ParamDef("sql", "STRING", BIZ_NOTE),)))
    store.register(parse_entry(API_RAW, API_RAW["name"]).to_record())
    group = tmp_path / "g.yaml"
    group.write_text(GROUP, encoding="utf-8")
    wl = wc.Whitelist(store, wc.WhitelistOptions(groups=(wc.load_source(group),)))
    return server.App(store=store, instances=InstanceMap({DATA_IP: "p"}), token=TOKEN, settings=Settings(),
                      whitelist=wl, api=api_invoke.ApiOptions(project_id=PROJECT))


def _list(app):
    _st, body = app.handle("POST", app.list_path, {"auth": TOKEN},
                           json.dumps({"dataIp": DATA_IP, "limit": 1000}).encode())
    return {d["cmd_name"]: d for d in body["result"]["list"]}


def test_listing_params_carry_only_spec_fields_without_description(tmp_path):
    details = _list(_app(tmp_path))
    assert set(details) == {"health.activity_top", "sqltune.plan_text", API_RAW["name"], "查看慢 sql", "库内对象数"}
    params = [p for d in details.values() for p in d["param"]]
    assert params and all(tuple(p) == server.OPERATION_PARAM_KEYS for p in params)
    assert all(p["description"] == "" for p in params)
    # 规范其余三项照旧:dbName 排第一且非必填,API 的必填取登记
    assert [(p["param_name"], p["required"]) for p in details["库内对象数"]["param"]] == [("dbName", False), ("k", True)]
    assert [(p["param_name"], p["required"]) for p in details[API_RAW["name"]]["param"]] == [("id", False),
                                                                                            ("limit", False)]
    assert [p["data_type"] for p in details["查看慢 sql"]["param"]] == ["Integer"]


def test_spec_param_drops_unknown_keys_and_leaves_input_alone():
    raw = {"param_name": "n", "data_type": "Integer", "required": True, "description": "运行超过多少秒", "extra": 1}
    snapshot = dict(raw)
    assert server.spec_param(raw) == {"param_name": "n", "data_type": "Integer", "required": True, "description": ""}
    assert raw == snapshot
    assert server.spec_param({"param_name": "x"}) == {"param_name": "x", "description": ""}


def test_product_still_reads_our_notes_from_local_registry(tmp_path):
    ops = [gc.to_operation(d) for d in _list(_app(tmp_path)).values()]
    built = cat.build(ops, wlsettings.load({}), local=LOCAL, owners={"health.activity_top": "gaussdb-health"})
    entries = {e.name: e for e in built.entries}
    ours = entries["health.activity_top"]
    assert (ours.origin, [(p.name, p.description) for p in ours.params]) == ("ours", [("limit", OURS_NOTE)])
    biz = entries["sqltune.plan_text"]
    assert [(p.name, p.description) for p in biz.user_params] == [("sql", BIZ_NOTE)]
    site = entries["查看慢 sql"]
    assert (site.origin, [(p.name, p.description) for p in site.params]) == ("site", [("n", "")])
    assert all(p.description == "" for p in entries["库内对象数"].params + entries[API_RAW["name"]].params)
