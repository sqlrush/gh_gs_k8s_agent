"""L0 · 白名单索引与客户端(common/wl/catalog.py、localdefs.py、doctor.py;common/grmp/client.py 的 operations / invoke_id)。"""
import json
import pathlib
import sys

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.grmp import client as gc  # noqa: E402
from common.grmp.client import GrmpClient, GrmpError, GrmpRunner, Operation, OperationParam  # noqa: E402
from common.wl import catalog as cat  # noqa: E402
from common.wl import doctor, localdefs, settings  # noqa: E402
from common.wl.localdefs import LocalDef  # noqa: E402

S = settings.load({})
BGW = "SELECT checkpoints_timed, checkpoints_req FROM pg_stat_bgwriter;\n"
LOCAL = {"health.bgwriter": LocalDef("health.bgwriter", BGW, "health", "检查点统计"),
         "adhoc.activity": LocalDef("adhoc.activity", "SELECT * FROM pg_stat_activity LIMIT {{limit}};\n", "adhoc")}


def _op(i, name, cmd, kind="SQL", params=()):
    return Operation(i, name, kind, cmd, params=tuple(OperationParam(*p) for p in params))


def _build(ops, local=LOCAL, owners=None, s=S):
    return cat.build(ops, s, local=local, owners={"health.bgwriter": "gaussdb-health"} if owners is None else owners)


def test_origin_owner_and_exec_db():
    c = _build([_op("1", "health.bgwriter", BGW), _op("2", "adhoc.activity", None, params=[("limit", "Integer")]),
                _op("3", "查看备库冲突", "SELECT datname FROM pg_stat_database_conflicts WHERE datname = '{{d}}'",
                    params=[("dbName", "String", False), ("d", "String")])])
    e1, e2, e3 = c.entries
    assert (e1.origin, e1.owner_skill, e1.runnable) == ("ours", "gaussdb-health", True)
    assert (e2.origin, e2.body_from, e2.runnable) == ("adhoc", "local", True)
    assert (e3.origin, e3.exec_db, [p.name for p in e3.user_params]) == ("site", "business", ["d"])
    assert c.with_body is True and c.meta()["total"] == 3


@pytest.mark.parametrize("cmd,code", [
    (None, cat.NO_BODY), ("", cat.NO_BODY), ("   ", cat.NO_BODY),
    ("SELECT a, b FROM t WHERE x = '{{p}}", cat.TRUNCATED), ("SELECT a, (b FROM t", cat.TRUNCATED),
    ("SELECT a, b FROM t WHERE", cat.TRUNCATED), ("SELECT a, b FROM", cat.TRUNCATED), ("SELECT a, b,", cat.TRUNCATED),
    ("SELECT a FROM t WHERE x =", cat.TRUNCATED), ("SELECT a FROM t ...", cat.TRUNCATED),
    ("SELECT a FROM t /* x", cat.TRUNCATED), ("SELECT a FROM t", cat.TRUNCATED),
])
def test_site_body_unknown_or_truncated(cmd, code):
    c = _build([_op("9", "本行条目", cmd, params=[("p", "String")])])
    e = c.entries[0]
    assert not e.runnable and e.reason_code == code


def test_common_cut_length_marks_truncation():
    ops = [_op(str(i), "e%d" % i, ("SELECT a%d FROM pg_class" % i)[:15]) for i in range(3)] + [
        _op("9", "short", "SELECT 1 AS x")]
    c = _build(ops, local={})
    assert [e.reason_code for e in c.entries] == [cat.TRUNCATED] * 3 + [""]


def test_our_entry_survives_omitted_or_truncated_body():
    for cmd in (None, "", BGW[:30]):
        e = _build([_op("1", "health.bgwriter", cmd)]).entries[0]
        assert e.runnable and e.body_from == "local" and e.sql == BGW


def test_our_entry_with_different_server_body_uses_server_version():
    e = _build([_op("1", "health.bgwriter", "SELECT pg_stat_reset();")]).entries[0]
    assert not e.runnable and e.reason_code == cat.WRITE


@pytest.mark.parametrize("cmd,kind,code", [
    ("print(1)", "PYTHON", cat.NON_SQL), ('{"api": 1}', "API", cat.NON_SQL),
    ("SELECT pg_terminate_backend(1)", "SQL", cat.WRITE), ("SELECT f_custom(1)", "SQL", cat.DOUBTFUL),
    ("EXPLAIN (ANALYZE false) {{sql}}", "SQL", cat.EXPLAIN), ("EXPLAIN ANALYZE {{sql}}", "SQL", cat.WRITE),
    ("SELECT 1; SELECT 2", "SQL", cat.WRITE),
])
def test_not_runnable_reasons(cmd, kind, code):
    params = [("sql", "String")] if "{{sql}}" in cmd else []
    e = _build([_op("5", "x", cmd, kind, params)]).entries[0]
    assert not e.runnable and e.reason_code == code and e.reason


def test_doubtful_allowed_by_switch():
    e = _build([_op("5", "x", "SELECT f_custom(1)")], s=settings.load({"GSDB_WL_DOUBTFUL": "allow"})).entries[0]
    assert e.runnable


def test_summary_has_no_body():
    e = _build([_op("1", "health.bgwriter", BGW)]).entries[0]
    assert "FROM" not in json.dumps(e.summary(), ensure_ascii=False)
    assert e.summary()["columns"] == ["checkpoints_timed", "checkpoints_req"]


def test_doctor_summary_shape():
    c = _build([_op("1", "health.bgwriter", BGW), _op("2", "x", "print(1)", "PYTHON"), _op("3", "api.a", "{}", "API"),
                _op("4", "s", None), _op("5", "t", "SELECT pg_stat_reset()")])
    out = doctor.summarize_catalog(c)
    assert out == {"total": 5, "by_type": {"SQL": 3, "API": 1, "PYTHON": 1}, "with_body": True, "runnable": 1,
                   "not_runnable": {cat.NON_SQL: 2, cat.NO_BODY: 1, cat.WRITE: 1},
                   "origin": {"ours": 1, "adhoc": 0, "site": 4}}


def test_doctor_refuses_direct_runner():
    class Direct:
        whitelist_only = False
    with pytest.raises(ValueError):
        doctor.summarize(Direct())


def test_local_defs_and_owners_from_repo():
    local = localdefs.local_defs()
    assert local["health.bgwriter"].group == "health" and "pg_stat_bgwriter" in local["health.bgwriter"].sql
    owners = localdefs.owners_of(("health.bgwriter", "lockwait.chain", "health.db_info"))
    assert owners["health.bgwriter"] == "gaussdb-health"
    assert owners["lockwait.chain"] == "gaussdb-lockwait"
    assert "health.db_info" not in owners                    # 不交付的条目:没有技能在用


def test_local_defs_tolerate_unknown_keys(tmp_path):
    (tmp_path / "adhoc").mkdir()
    (tmp_path / "adhoc" / "activity.yaml").write_text(
        "name: adhoc.activity\ndynamic: true\nsql: |\n  SELECT * FROM pg_stat_activity LIMIT {{limit}};\n"
        "params:\n  - key: limit\n    type: INTEGER\n", encoding="utf-8")
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "x.yaml").write_text("name: api.x\n", encoding="utf-8")
    got = localdefs.local_defs(tmp_path)
    assert list(got) == ["adhoc.activity"] and got["adhoc.activity"].group == "adhoc"


def test_build_does_not_modify_input():
    ops = [_op("1", "health.bgwriter", BGW)]
    before = list(ops)
    _build(ops)
    assert ops == before


# ---------------------------------------------------------------- 客户端:operations / invoke_id

LIST = [
    {"id": "56", "cmd_name": "查看数据库相关信息 1", "cmd_type": "SQL", "cmd": "SELECT datname FROM pg_database",
     "param": []},
    {"id": "57", "cmd_name": "查看数据库相关信息 1", "cmd_type": "SQL", "cmd": "SELECT 2", "param": []},
    {"id": "601", "cmd_name": "查看备库冲突", "cmd_type": "SQL",
     "param": [{"param_name": "db_name", "data_type": "String", "required": True, "description": "库名"}]},
    {"id": "605", "cmd_name": "函数统计", "cmd_type": "SQL", "cmd": "SELECT 1",
     "param": [{"param_name": "dbName", "data_type": "String", "required": False, "description": ""},
               {"param_name": "t", "data_type": "DateTime", "required": True, "description": ""}]},
]


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))          # 清单的磁盘缓存与诊断日志落在临时目录


class FakeClient(GrmpClient):
    def __init__(self, responses):
        super().__init__("http://127.0.0.1:1", "x" * 32, "10.0.0.9", path_prefix="/p")
        self.posts = []
        self._responses = list(responses)

    def _post(self, path, payload):
        self.posts.append((path, json.loads(json.dumps(payload))))
        if path == self.list_path:
            return {"code": "0", "result": {"list": LIST, "hasNextPage": False}}
        resp = self._responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp


OK = {"status": "finished", "result": {"type": "array", "data": [{"a": "1"}]}, "task_id": "t"}


def test_operations_keep_duplicates_and_sql_cmd():
    c = FakeClient([])
    ops = c.operations()
    assert [o.id for o in ops] == ["56", "57", "601", "605"]
    assert ops[0].cmd == "SELECT datname FROM pg_database" and ops[2].cmd is None
    assert ops[2].params[0] == OperationParam("db_name", "String", True, "库名")
    assert ops[3].params[0].required is False and c.operations_fetched_at() > 0
    assert c._cmds == {}                                    # 管控 API 的 cmd 表照旧只有 API 条目


def test_invoke_id_payload_and_datetime_padding():
    c = FakeClient([OK])
    assert c.invoke_id("605", {"dbName": "biz", "t": "2026-12-16 10:00"}) == [{"a": "1"}]
    path, payload = c.posts[-1]
    assert path.endswith("/invoke") and set(payload) == {"dataIp", "id", "param"}
    assert payload["id"] == "605" and payload["param"] == [
        {"param_name": "dbName", "param_value": "biz"}, {"param_name": "t", "param_value": "2026-12-16 10:00:00"}]


def test_invoke_id_without_params_has_no_param_key():
    c = FakeClient([OK])
    c.invoke_id("57")
    assert set(c.posts[-1][1]) == {"dataIp", "id"}


def test_invoke_id_failure_envelope():
    c = FakeClient([{"status": "failed", "msg": "boom", "task_id": "t"}])
    with pytest.raises(GrmpError) as exc:
        c.invoke_id("56")
    assert "boom" in str(exc.value)


def test_invoke_id_retries_empty_db_with_postgres():
    c = FakeClient([GrmpError("调用中间件失败：HTTP 400 ；中间件返回：数据库[]在目标高斯实例中不存在"), OK])
    assert c.invoke_id("605", {"t": "2026-12-16 10:00:00"}) == [{"a": "1"}]
    assert c.posts[-1][1]["param"][0] == {"param_name": "dbName", "param_value": "postgres"}


def test_invoke_id_stale_invalidates_and_raises_without_retry():
    c = FakeClient([{"status": "failed", "msg": "脚本 id=57 不存在。", "task_id": "t"}, OK])
    c.operations()
    with pytest.raises(GrmpError):
        c.invoke_id("57")
    assert c._details == () and len([p for p in c.posts if p[0].endswith("/invoke")]) == 1


def test_invoke_id_requires_id():
    with pytest.raises(GrmpError):
        FakeClient([]).invoke_id("  ")


def test_runner_exposes_id_calls():
    c = FakeClient([OK])
    r = GrmpRunner(c)
    assert r.run_id("56") == [{"a": "1"}] and len(r.operations()) == 4


def test_to_operation_does_not_modify_input():
    raw = dict(LIST[2])
    gc.to_operation(raw)
    assert raw == LIST[2]


def test_cached_bodies_reads_disk_only(tmp_path):
    folder = tmp_path / "grmp_ops"
    folder.mkdir()
    (folder / "a.json").write_text(json.dumps({"ts": 1, "list": [
        {"cmd_name": "x", "cmd_type": "SQL", "cmd": "SELECT 1 FROM pg_database"},
        {"cmd_name": "y", "cmd_type": "API", "cmd": "{}"}, {"cmd_name": "z", "cmd_type": "SQL"}]}), encoding="utf-8")
    (folder / "bad.json").write_text("{", encoding="utf-8")
    bodies = cat.cached_bodies(tmp_path)
    assert bodies[0] == "SELECT 1 FROM pg_database" and "{}" not in bodies
    assert any("pg_stat_bgwriter" in b for b in bodies)            # 我方登记目录的正文也在
