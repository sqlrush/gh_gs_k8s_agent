"""首诊命令自带登录的接线(v1.7.7):命令按 SKILL.md 的原样写法执行 ——
  diagnose.py triage --alias <别名> --query-stdin <<'QUESTION' … QUESTION
  diagnose.py triage --ip <实例IP> --database <库名> --query-stdin …
  diagnose.py triage --session <句柄> --query-stdin …(已登录,照旧复用)
login.py 换成假的(不连中间件),取数用假的 Runner;登录后的会话是真写进会话目录的。"""
import io
import json
from types import SimpleNamespace

from common.config import Connection, InstanceAlias
from common.triage import autologin
from test_triage_detail_units import Runner, diagnose_cli

QUESTION = "核心库从一刻钟前开始交易大面积超时，帮我查一下原因"
ALIASES = [InstanceAlias("db-primary", "10.0.0.9", "coredb", "主库(默认实例)"),
           InstanceAlias("db-standby1", "10.0.0.10", "coredb", "备库 1")]


def _env(tmp_path, monkeypatch, aliases=ALIASES):
    from common import session
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.setenv("GSDB_MUST_CHECK", "0")
    monkeypatch.setenv("GSDB_RENDER_CALL", "call-1")
    monkeypatch.delenv("INSPECT_HOME", raising=False)
    monkeypatch.setenv(session.ENV_HANDLE, "")
    monkeypatch.delenv(session.ENV_HANDLE)
    monkeypatch.setattr(session, "_selected", None)
    cli = diagnose_cli()
    monkeypatch.setattr(cli.gconfig, "instance_aliases", lambda: list(aliases))
    logins = []

    def fake_login(argv, **_kw):
        """假的 login.py:认得的别名 / 地址就真写一条会话,回 login.py 同样格式的「# 已登录」段。"""
        args = argv[2:]
        logins.append(args)
        alias = args[args.index("--alias") + 1] if "--alias" in args else ""
        hit = next((a for a in aliases if a.name == alias), None)
        if alias and hit is None:
            return SimpleNamespace(returncode=2, stdout="", stderr="没有叫「%s」的实例别名。登记过的别名：…\n" % alias)
        ip = hit.ip if hit else args[args.index("--ip") + 1]
        db = args[args.index("--database") + 1] if "--database" in args else hit.database
        handle = session.save(Connection(name="api", type="gaussdb", host="grmp", port=5432, database=db, user="u", driver="grmp", data_ip=ip))
        out = ("# 已登录\n\n**会话句柄：`%s`**（%s / %s）\n\n本对话的数据库命令带 `--session %s`。\n\n"
               "| 项 | 值 |\n|---|---|\n| 实例 IP（dataIp） | %s |\n\n会话已写入 `x`。\n\n## 这个库的 SQL 白名单（3 条）\n"
               % (handle, ip, db, handle, ip))
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    real = autologin.login
    monkeypatch.setattr(cli.tautologin, "login", lambda target, script, **kw: real(target, script, **{**kw, "run": fake_login}))
    monkeypatch.setattr(cli, "_resolve_runner_and_key", lambda *_a, **_kw: (
        Runner(), cli.ep_store.instance_key_for(session.current()), None))
    return cli, logins


def _triage(cli, monkeypatch, capsys, *argv):
    monkeypatch.setattr("sys.stdin", io.StringIO(QUESTION + "\n"))
    code = cli.main(["triage", *argv, "--query-stdin"])
    out = capsys.readouterr()
    body, _, clock = out.out.rpartition("GSDB_TRIAGE_CLOCK ")
    return code, body, json.loads(clock) if clock else {}, out.err


def test_alias_logs_in_and_the_triage_runs_on_the_new_session(tmp_path, monkeypatch, capsys):
    from common import session
    cli, logins = _env(tmp_path, monkeypatch)
    code, body, clock, _err = _triage(cli, monkeypatch, capsys, "--alias", "db-primary")
    assert code == 0 and logins == [["--alias", "db-primary"]]
    assert body.startswith("# 已登录\n\n**会话句柄：`%s`**（10.0.0.9 / coredb）" % clock["session"])
    assert "## 这个库的 SQL 白名单" not in body and "login.py --status --session " + clock["session"] in body
    assert session.current_handle() == clock["session"], "后面的 record / plan-branch 子进程继承这个句柄"
    assert clock["submission"] and body.endswith(clock["submission"])


def test_ip_and_database_log_in_as_given(tmp_path, monkeypatch, capsys):
    cli, logins = _env(tmp_path, monkeypatch)
    code, body, _clock, _err = _triage(cli, monkeypatch, capsys, "--ip", "10.0.0.10", "--database", "appdb")
    assert code == 0 and logins == [["--ip", "10.0.0.10", "--database", "appdb"]] and "（10.0.0.10 / appdb）" in body


def test_unknown_alias_falls_back_to_the_default_instance_and_says_so_first(tmp_path, monkeypatch, capsys):
    cli, logins = _env(tmp_path, monkeypatch)
    code, body, _clock, _err = _triage(cli, monkeypatch, capsys, "--alias", "orderdb")
    assert code == 0 and logins == [["--alias", "orderdb"], ["--alias", "db-primary"]]
    first = body.split("\n", 1)[0]
    assert "别名「orderdb」没有登记" in first and "db-primary" in first and "10.0.0.9" in first


def test_no_session_and_no_target_uses_the_default_instance(tmp_path, monkeypatch, capsys):
    cli, logins = _env(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "_resolve_runner_and_key", _needs_session(cli))
    code, body, _clock, _err = _triage(cli, monkeypatch, capsys)
    assert code == 0 and logins == [["--alias", "db-primary"]] and body.startswith(autologin.NOTE_UNNAMED[:10])


def _needs_session(cli):
    from common import session

    def resolve(*_a, **_kw):
        conn = session.current()
        if conn is None:
            raise cli.ConfigError("本对话未登录。")
        return Runner(), cli.ep_store.instance_key_for(conn), None
    return resolve


def test_existing_session_is_reused_without_logging_in(tmp_path, monkeypatch, capsys):
    from common import session
    cli, logins = _env(tmp_path, monkeypatch)
    handle = session.save(Connection(name="api", type="gaussdb", host="grmp", port=5432, database="coredb", user="u", driver="grmp", data_ip="10.0.0.9"))
    code, body, clock, _err = _triage(cli, monkeypatch, capsys, "--session", handle)
    assert code == 0 and logins == [] and clock["session"] == handle and not body.startswith("# 已登录")
    code, _body, clock, _err = _triage(cli, monkeypatch, capsys, "--session", handle, "--alias", "db-primary")
    assert code == 0 and logins == [] and clock["session"] == handle, "同一实例:照旧复用"


def test_switching_instance_in_a_follow_up_logs_in_to_the_new_one(tmp_path, monkeypatch, capsys):
    from common import session
    cli, logins = _env(tmp_path, monkeypatch)
    old = session.save(Connection(name="api", type="gaussdb", host="grmp", port=5432, database="coredb", user="u", driver="grmp", data_ip="10.0.0.9"))
    code, body, clock, _err = _triage(cli, monkeypatch, capsys, "--session", old, "--alias", "db-standby1")
    assert code == 0 and logins == [["--alias", "db-standby1"]] and clock["session"] != old
    assert "（10.0.0.10 / coredb）" in body


def test_without_a_default_instance_triage_stops_and_lists_the_aliases(tmp_path, monkeypatch, capsys):
    plain = [InstanceAlias("a1", "10.0.0.1", "d"), InstanceAlias("a2", "10.0.0.2", "d")]
    cli, logins = _env(tmp_path, monkeypatch, aliases=plain)
    monkeypatch.setattr(cli, "_resolve_runner_and_key", _needs_session(cli))
    code, body, clock, err = _triage(cli, monkeypatch, capsys)
    assert code == 2 and logins == [] and not clock and "a1、a2" in err and "triage --alias" in err
