"""grmp-mock 的评测开关(2026-12-01,eval/harbor 用):

  --fail-all / --fail-script  命中的脚本不执行,按现场形态回 HTTP 400「agent诊断脚本执行失败」;接口一照常(登录能过)
  --access-log                逐次调用记一行 JSON(接口、dataIp、脚本名、状态、成败),不记参数与结果集
  --bind                      监听地址(默认 127.0.0.1;只在隔离的容器网络里当 sidecar 时改)
"""
import json
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.grmp import script as sc  # noqa: E402
from common.grmp.placeholder import ParamDef  # noqa: E402
from common.grmp.settings import Settings  # noqa: E402
from grmp_middleware.grmp_mock import access_log as alog  # noqa: E402
from grmp_middleware.grmp_mock import instances as inst, store as st  # noqa: E402
from grmp_middleware.grmp_mock import server  # noqa: E402
from grmp_middleware.grmp_mock import __main__ as mock_main  # noqa: E402
from grmp_middleware.grmp_mock.http_server import BIND_HOST, serve  # noqa: E402

LIST_PATH = "/example/grmp/diagnostic/agent/common-operations"
INVOKE_PATH = LIST_PATH + "/invoke"
TOKEN = "0123456789abcdef0123456789abcdef"
DATA_IP = "10.0.0.9"


class _Db:
    def __init__(self, executed):
        self.executed = executed

    def set_statement_timeout(self, _s):
        pass

    def query(self, sql):
        self.executed.append(sql)
        return ["ok"], [("1",)]

    def close(self):
        pass


def _app(tmp_path, executed, **kw):
    store = st.ScriptStore(tmp_path / "sc.db")
    store.register(sc.ScriptRecord(script_name="health.overview", script_content="SELECT 1 AS ok"))
    store.register(sc.ScriptRecord(script_name="health.xact_long", script_content="SELECT 1 AS ok"))
    store.register(sc.ScriptRecord(script_name="lockwait.pairs", script_content="SELECT {{n}} AS ok",
                                   params=(ParamDef(key="n", type="INTEGER", description="n"),)))
    return server.App(store=store, instances=inst.InstanceMap({DATA_IP: "og"}), token=TOKEN, settings=Settings(),
                      open_db=lambda name, read_only=True, database="": _Db(executed), **kw)


def _list(app):
    return app.handle("POST", LIST_PATH, {"auth": TOKEN}, json.dumps({"dataIp": DATA_IP}).encode())


def _invoke(app, name, values=None):
    _, listing = _list(app)
    sid = next(d["id"] for d in listing["result"]["list"] if d["cmd_name"] == name)
    body = {"dataIp": DATA_IP, "id": sid,
            "param": [{"param_name": k, "param_value": v} for k, v in (values or {}).items()]}
    return app.handle("POST", INVOKE_PATH, {"auth": TOKEN}, json.dumps(body).encode())


def test_fail_all_returns_bank_400_without_executing_but_listing_still_works(tmp_path):
    executed = []
    app = _app(tmp_path, executed, fail_scripts=("*",))
    status, listing = _list(app)
    assert status == 200 and listing["code"] == "0"            # 登录要用的接口一不受影响
    for name in ("health.overview", "lockwait.pairs"):
        status, payload = _invoke(app, name, {"n": "1"} if name == "lockwait.pairs" else None)
        assert status == 400
        assert payload["msg"] == server.BANK_EXEC_FAILED and "result" not in payload
    assert executed == []


def test_fail_script_pattern_only_fails_matching_scripts(tmp_path):
    executed = []
    app = _app(tmp_path, executed, fail_scripts=("health.xact*",))
    status, payload = _invoke(app, "health.xact_long")
    assert status == 400 and payload["msg"] == server.BANK_EXEC_FAILED
    status, payload = _invoke(app, "health.overview")
    assert status == 200 and payload["status"] == "finished"
    assert executed == ["SELECT 1 AS ok"]


def test_no_switch_means_nothing_fails(tmp_path):
    executed = []
    app = _app(tmp_path, executed)
    assert not app.fails_by_switch("health.overview")
    status, _ = _invoke(app, "health.overview")
    assert status == 200 and len(executed) == 1


def test_access_log_records_one_json_line_per_call_without_param_values(tmp_path):
    log = alog.AccessLog(tmp_path / "logs" / "access.jsonl")
    app = _app(tmp_path, [], fail_scripts=("health.xact*",), access_log=log)
    _invoke(app, "lockwait.pairs", {"n": "424242"})
    _invoke(app, "health.xact_long")
    lines = [json.loads(x) for x in log.path.read_text(encoding="utf-8").splitlines()]
    ops = [(e["op"], e["script"], e["status"], e["ok"]) for e in lines]
    assert ops == [("list", None, 200, True), ("invoke", "lockwait.pairs", 200, True),
                   ("list", None, 200, True), ("invoke", "health.xact_long", 400, False)]
    assert all(e["dataIp"] == DATA_IP for e in lines)
    assert lines[-1]["msg"] == server.BANK_EXEC_FAILED
    assert "424242" not in log.path.read_text(encoding="utf-8")   # 参数取值不进日志


def test_access_log_entry_tolerates_malformed_body():
    entry = alog.entry_for("invoke", b"{not json", 200, {"status": "failed", "msg": "x" * 500}, None)
    assert entry["ok"] is False and entry["dataIp"] is None and len(entry["msg"]) == alog.MSG_LIMIT


def test_serve_binds_loopback_by_default_and_given_host_when_asked():
    app = server.App(store=None, instances=inst.InstanceMap({}), token=TOKEN, settings=Settings())
    for kwargs, expect in (({}, BIND_HOST), ({"host": "127.0.0.1"}, "127.0.0.1")):
        httpd = serve(app, 0, quiet=True, **kwargs)
        try:
            assert httpd.server_address[0] == expect
        finally:
            httpd.server_close()
    assert BIND_HOST == "127.0.0.1"


def test_cli_rejects_missing_token_before_touching_switches(monkeypatch, capsys):
    monkeypatch.delenv("GRMP_AUTH_TOKEN", raising=False)
    assert mock_main.main(["--fail-all", "--bind", "0.0.0.0"]) == 2
    assert "GRMP_AUTH_TOKEN" in capsys.readouterr().err


def test_cli_help_lists_eval_switches(capsys):
    with pytest.raises(SystemExit):
        mock_main.main(["--help"])
    out = capsys.readouterr().out
    for flag in ("--fail-all", "--fail-script", "--access-log", "--bind"):
        assert flag in out
