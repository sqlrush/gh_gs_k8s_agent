"""首诊回包里的技能包版本是本版(v1.7.7 第 14 轮)。

现场:h-v177-quality14-legacy 各题首诊回包登录段都写「| 技能包 | agent-v1.7.6 |」—— agent/common/VERSION 没跟着
1.7.7 改。登录输出与部署自检都靠它告诉人「现在跑的是哪一版技能」(common/version.py),写错比不写更糟。

这里按 SKILL.md 的原样写法跑 diagnose.py triage --alias <别名> --query-stdin:login.py 换成调真登录段渲染
(login._describe)的假子进程,不连中间件。发版时 EXPECTED 与 agent/common/VERSION、k8s 清单的镜像标签一起改
(VERSION 与 USER_IMAGE_TAG 一致由 gateway/tests 守,清单与 changes.yaml 第一条一致由 release/tests 守)。
"""
import importlib.util
import io
import pathlib
from types import SimpleNamespace

from common.config import Connection, InstanceAlias
from common.triage import autologin
from common.version import package_version
from test_triage_detail_units import Runner, diagnose_cli

EXPECTED = "agent-v1.7.8"
LOGIN = pathlib.Path(__file__).resolve().parents[1] / "skills" / "gaussdb-login" / "scripts" / "login.py"
QUESTION = "核心库从一刻钟前开始交易大面积超时，帮我查一下原因"


def _login_module():
    spec = importlib.util.spec_from_file_location("login_version_under_test", LOGIN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_version_file_is_this_release():
    assert package_version() == EXPECTED


def test_triage_reply_shows_this_release_as_the_skill_package(tmp_path, monkeypatch, capsys):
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
    monkeypatch.setattr(cli.gconfig, "instance_aliases",
                        lambda: [InstanceAlias("db-primary", "10.0.0.9", "coredb", "主库(默认实例)")])
    login = _login_module()

    def fake_login(argv, **_kw):
        conn = Connection(name="api", type="gaussdb", host="grmp", port=5432, database="coredb", user="u",
                          driver="grmp", data_ip="10.0.0.9")
        handle = session.save(conn)
        out = login._describe(conn, "中间件应答正常", "/tmp/s.yaml", "主库（in_recovery=false）", handle=handle,
                              names=["health.overview"])
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    real = autologin.login
    monkeypatch.setattr(cli.tautologin, "login", lambda target, script, **kw: real(target, script, **{**kw, "run": fake_login}))
    monkeypatch.setattr(cli, "_resolve_runner_and_key", lambda *_a, **_kw: (
        Runner(), cli.ep_store.instance_key_for(session.current()), None))
    monkeypatch.setattr("sys.stdin", io.StringIO(QUESTION + "\n"))
    assert cli.main(["triage", "--alias", "db-primary", "--query-stdin"]) == 0
    body = capsys.readouterr().out.rpartition("GSDB_TRIAGE_CLOCK ")[0]
    assert "| 技能包 | %s |" % EXPECTED in body, body[:800]
    assert "agent-v1.7.6" not in body
