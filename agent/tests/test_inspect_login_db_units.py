"""巡检 start 的登录库:猜的库名不在实例上时改按默认库;没切到所问的库时回执写明;start --database。"""
import importlib.util
import pathlib
import time

import pytest

from common.inspect import analysis, connect, flow, platform_probe, rounds, workdir

ROOT = pathlib.Path(__file__).resolve().parents[1]
SID = "ses_logindb0001"


class _Conn:
    data_ip, host = "10.0.0.1", ""

    def __init__(self, database, route_db="", exec_database=""):
        self.database, self.route_db, self.exec_database = database, route_db, exec_database


@pytest.fixture
def world(tmp_path, monkeypatch):
    """实例上有 postgres 与 orderdb;其他库名按登录脚本的写法回「库清单里没有」。"""
    logins = []
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(flow.gconfig, "mode", lambda: "api")
    monkeypatch.setattr(flow, "_aliases", lambda: ())
    monkeypatch.setattr(connect, "known_names", lambda: ())

    def login(script, target, env=None):
        logins.append(target.argv)
        known = target.database in ("postgres", "orderdb")
        return connect.Login("hdl%02d" % len(logins), "主库",
                             "ok" if known else "**实例库清单里没有「%s」**（实例上的库：postgres、orderdb）" % target.database)

    def opened(handle):
        name = logins[int(handle[3:]) - 1][-1]
        return connect.Opened(object(), "10.0.0.1-5432", None, "", name,
                              exec_database="" if name in ("postgres", "orderdb") else "postgres")

    monkeypatch.setattr(connect, "login", login)
    monkeypatch.setattr(connect, "open_session", opened)
    monkeypatch.setattr(rounds, "round_one", lambda inputs, budget: rounds.RoundOne(
        pack=None, probe=platform_probe.probe(None, time.monotonic() + 5), alert=None, failures=()))
    monkeypatch.setattr(rounds, "round_two", lambda inputs, budget: analysis.Bridged(analysis.ONSET, error="x"))
    env = {workdir.ENV_WORK: str(tmp_path / "work"), workdir.ENV_SESSION_ID: SID, workdir.ENV_SESSION_TITLE: "t",
           workdir.ENV_SESSION_CREATED_MS: str(int(time.time() * 1000))}
    return logins, flow.Runtime(env, "/x/login.py", "/x/inspect.py"), pathlib.Path(env[workdir.ENV_WORK]) / SID


def test_the_named_database_is_the_one_logged_in_and_reported(world):
    logins, rt, work = world
    _code, text = flow.start("巡检 10.0.0.1，业务库 orderdb，CPU 高", rt)
    assert logins == [("--ip", "10.0.0.1", "--database", "orderdb")]
    assert "库 orderdb" in text and "按 postgres 登录" not in text
    assert workdir.load_state(work)["db"] == "orderdb"


def test_a_wrong_guess_falls_back_to_the_default_database_with_a_note(world):
    logins, rt, work = world
    _code, text = flow.start("10.0.0.1 paycenter 很慢", rt)
    assert [a[-1] for a in logins] == ["paycenter", "postgres"]
    assert "「paycenter」不在实例的库清单里" in text and workdir.load_state(work)["db"] == "postgres"


def test_a_stated_database_missing_from_the_instance_is_kept_and_the_gap_is_reported(world):
    """与诊断侧登录一致:写明的库名照登记,但读数实际取自哪个库要说清,不当成已经登录了那个库。"""
    logins, rt, work = world
    _code, text = flow.start("巡检 10.0.0.1，业务库 ordrdb，CPU 高", rt)
    assert [a[-1] for a in logins] == ["ordrdb"]
    assert "没有切到「ordrdb」，读数取自 postgres" in text
    assert "没有切到「ordrdb」" in workdir.load_state(work)["db_note"]


def test_database_given_by_the_agent_reaches_the_login(world):
    logins, rt, _work = world
    flow.start("看看 10.0.0.1，下单走的 orderdb 很慢", rt, given_db="orderdb")
    assert logins == [("--ip", "10.0.0.1", "--database", "orderdb")]


def test_choice_between_two_databases_is_kept_in_the_state(world):
    logins, rt, work = world
    _code, text = flow.start("10.0.0.1 业务库 orderdb 和业务库 paydb 都慢", rt, given_db="orderdb")
    assert logins == [("--ip", "10.0.0.1", "--database", "orderdb")]
    assert "只看了这个库" in workdir.load_state(work)["db_note"] and "paydb" in text


def test_start_command_passes_the_database_on(monkeypatch):
    spec = importlib.util.spec_from_file_location("inspect_cli_db", ROOT / "skills/gaussdb-inspect/scripts/inspect.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    seen = {}
    monkeypatch.setattr(cli.flow, "start", lambda raw, rt, given_db="": seen.update(raw=raw, db=given_db) or (0, "ok"))
    monkeypatch.setenv(workdir.ENV_TRIGGER_TEXT, "看看 10.0.0.1，下单走的 orderdb 很慢")
    assert cli.main(["start", "--stdin", "--database", "orderdb"]) == 0
    assert seen == {"raw": "看看 10.0.0.1，下单走的 orderdb 很慢", "db": "orderdb"}


def test_the_marker_is_the_wording_the_login_script_prints():
    text = (ROOT / "skills/gaussdb-login/scripts/login.py").read_text(encoding="utf-8")
    assert "**" + connect.UNLISTED + "「" in text
