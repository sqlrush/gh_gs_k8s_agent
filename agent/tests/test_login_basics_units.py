"""登录一次就答得出的基本信息:数据库版本、登录账号、主备(v1.5.9)。

2026-12-03 现场:用户问「请确认当前数据库会话状态,并显示数据库版本和当前角色」,登录结果里没有版本和账号,
模型 grep 技能源码、读白名单文档,十几轮后用不存在的对象名触发报错才带出 current_user,耗时好几分钟。
钉住:两种模式的登录表格都有「数据库版本」「登录账号」两行;取数复用已登记的脚本(不新增白名单);
`--status` 读登录时记下的,不再查库;会话过期照常提示重新登录。
"""
import importlib.util
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-login" / "scripts"
sys.path.insert(0, str(_ROOT))

from common import session  # noqa: E402
from common.config import Connection  # noqa: E402
from common.grmp.registry import Registry  # noqa: E402


def _load():
    spec = importlib.util.spec_from_file_location("login_basics_under_test", _SCRIPTS / "login.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


login = _load()
sessinfo = login.sessinfo

GAUSS = ("PostgreSQL 9.2.4 (GaussDB Kernel 505.2.1.SPC0600 build 8f1c2a3b) compiled at 2025-06-30 10:00:00 "
         "commit 0 last mr 1234 on x86_64-unknown-linux-gnu, compiled by g++ (GCC) 10.3.0, 64-bit")
OG = "PostgreSQL 9.2.4 (openGauss 5.0.0 build a07d57c3) compiled at 2023-03-29 03:07:56 commit 0 last mr"


class _VersionRunner:
    def __init__(self, broken=()):
        self.broken, self.calls = set(broken), []

    def run(self, script, values=None):
        self.calls.append(script)
        if script in self.broken:
            raise RuntimeError("调用中间件失败：HTTP 400")
        return [{"version": GAUSS}]


@pytest.fixture()
def api_home(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GRMP_AUTH_TOKEN", "test-token")
    (tmp_path / "config.yaml").write_text(
        "connection_mode: api\napi_connection:\n  - host: 127.0.0.1\n    port: 8769\n"
        "    token_env: GRMP_AUTH_TOKEN\n", encoding="utf-8")
    monkeypatch.delenv(session.ENV_HANDLE, raising=False)
    session.use(None)
    monkeypatch.setattr(login, "_verify", lambda conn: (True, "中间件应答正常"))
    monkeypatch.setattr(login, "_probe_role", lambda conn: "主库（in_recovery=false）")
    monkeypatch.setattr(login, "whitelist", lambda conn: ["health.overview"])
    monkeypatch.setattr(login, "_check_database",
                        lambda conn: login.DbCheck("ok", conn.database, user="gsdb_diag"))
    monkeypatch.setattr(sessinfo, "probe_version", lambda conn: sessinfo.short_version(GAUSS))
    yield tmp_path
    session.use(None)


def _row(out, key):
    return next(ln for ln in out.splitlines() if ln.startswith("| %s |" % key))


# ---------------------------------------------------------------- 版本串

@pytest.mark.parametrize("raw,want", [
    (GAUSS, "GaussDB Kernel 505.2.1.SPC0600 build 8f1c2a3b"),
    (OG, "openGauss 5.0.0 build a07d57c3"),
    ("PostgreSQL 9.2.4 on x86_64", "PostgreSQL 9.2.4 on x86_64"),
])
def test_the_version_string_is_shortened_to_what_a_user_reads(raw, want):
    assert sessinfo.short_version(raw) == want


def test_the_version_reuses_registered_scripts_and_falls_back(monkeypatch):
    r = _VersionRunner(broken={"sqltune.version"})
    monkeypatch.setattr(sessinfo.access, "runner_for", lambda conn: r)
    assert sessinfo.probe_version(object()) == "GaussDB Kernel 505.2.1.SPC0600 build 8f1c2a3b"
    assert r.calls == ["sqltune.version", "proctune.db_version"]
    reg = set(Registry().names())
    assert set(sessinfo.VERSION_SCRIPTS) <= reg, "不新增白名单:两条都是已登记的脚本"


def test_a_version_that_cannot_be_read_says_so(monkeypatch):
    monkeypatch.setattr(sessinfo.access, "runner_for",
                        lambda conn: _VersionRunner(broken=set(sessinfo.VERSION_SCRIPTS)))
    assert sessinfo.probe_version(object()).startswith("取不到（调用中间件失败")


def test_the_account_comes_from_the_database_check_that_already_ran(monkeypatch):
    """api 模式的账号来自库名核对那条脚本(procinfo.locate_context)已经带回的 current_user —— 不多跑脚本。"""
    class _R:
        def run(self, script, values=None):
            return [{"db": "postgres", "usr": "gsdb_diag", "databases": "postgres, appdb"}]
    monkeypatch.setattr(login.access, "runner_for", lambda conn: _R())
    conn = Connection(name="10-0-0-9-postgres", type="gaussdb", host="h", port=1, database="postgres",
                      user="grmp", driver="grmp", data_ip="10.0.0.9", app="api")
    assert login._check_database(conn).user == "gsdb_diag"


# ---------------------------------------------------------------- 登录表格

def test_api_login_table_shows_version_and_account(api_home, capsys):
    assert login.main(["--ip", "10.0.0.9", "--database", "postgres"]) == 0
    out = capsys.readouterr().out
    assert _row(out, "数据库版本") == "| 数据库版本 | GaussDB Kernel 505.2.1.SPC0600 build 8f1c2a3b |"
    assert _row(out, "登录账号") == "| 登录账号 | gsdb_diag |"
    assert _row(out, "主备") == "| 主备 | 主库（in_recovery=false） |"


def test_gsql_login_table_has_the_same_rows_and_verify_no_longer_carries_the_version():
    conn = Connection(name="og5", type="opengauss", host="127.0.0.1", port=5433, database="appdb",
                      user="diag", driver="psycopg2", app="core")
    facts = sessinfo.Facts(version="openGauss 5.0.0 build a07d57c3", account="diag", role="主库（in_recovery=false）")
    out = login._describe(conn, "连接正常", "/tmp/s.yaml", facts.role, facts=facts)
    assert _row(out, "数据库版本") == "| 数据库版本 | openGauss 5.0.0 build a07d57c3 |"
    assert _row(out, "登录账号") == "| 登录账号 | diag |"
    assert _row(out, "验证") == "| 验证 | 连接正常 |"


def test_gsql_verify_note_is_just_the_connectivity(monkeypatch):
    class _Db:
        def query(self, sql):
            return ["?column?"], [[1]]

        def close(self):
            pass
    monkeypatch.setattr(login.Database, "open", lambda *a, **k: _Db())
    monkeypatch.setattr(login, "secret_for", lambda conn: "x")
    assert login._verify_direct(object()) == (True, "连接正常")


# ---------------------------------------------------------------- --status 不重复查库

def _forbid_db(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("--status 不该再查库")
    for target in (login.access, sessinfo.access):
        monkeypatch.setattr(target, "runner_for", boom)
    monkeypatch.setattr(sessinfo, "probe_version", boom)
    monkeypatch.setattr(login, "_probe_role", boom)
    monkeypatch.setattr(login, "_check_database", boom)


def test_status_answers_from_what_login_recorded_without_querying(api_home, capsys, monkeypatch):
    login.main(["--ip", "10.0.0.9", "--database", "postgres"])
    capsys.readouterr()
    (info,) = session.list_sessions()
    _forbid_db(monkeypatch)
    assert login.main(["--status", "--session", info.handle]) == 0
    out = capsys.readouterr().out
    assert info.handle in out and "postgres" in out
    assert _row(out, "数据库版本") == "| 数据库版本 | GaussDB Kernel 505.2.1.SPC0600 build 8f1c2a3b |"
    assert _row(out, "登录账号") == "| 登录账号 | gsdb_diag |"
    assert _row(out, "主备") == "| 主备 | 主库（in_recovery=false） |"
    assert _row(out, "取数的库") == "| 取数的库 | postgres |"
    assert "没有重新查库" in out


def test_status_on_an_expired_handle_says_log_in_again(api_home, capsys, monkeypatch):
    _forbid_db(monkeypatch)
    assert login.main(["--status", "--session", "abcd2345efgh"]) == 2
    assert "不存在或已过期。重新运行 gaussdb-login 登录" in capsys.readouterr().out


def test_status_on_a_session_logged_in_by_an_older_version_says_what_to_do(api_home, capsys, monkeypatch):
    login.main(["--ip", "10.0.0.9", "--database", "postgres"])
    capsys.readouterr()
    (info,) = session.list_sessions()
    info.path.with_suffix(session.INFO_SUFFIX).unlink()          # 旧版登录的会话:没有 .info
    _forbid_db(monkeypatch)
    login.main(["--status", "--session", info.handle])
    out = capsys.readouterr().out
    assert "登录时没有记下数据库版本、登录账号与主备" in out and "重新运行 gaussdb-login 登录" in out


def test_no_verify_records_nothing_and_status_says_so(api_home, capsys, monkeypatch):
    login.main(["--ip", "10.0.0.9", "--database", "postgres", "--no-verify"])
    capsys.readouterr()
    (info,) = session.list_sessions()
    _forbid_db(monkeypatch)
    login.main(["--status", "--session", info.handle])
    assert "登录时没有记下" in capsys.readouterr().out


# ---------------------------------------------------------------- .info 跟着会话走

def test_logout_and_expiry_take_the_info_file_with_them(api_home, capsys, monkeypatch):
    login.main(["--ip", "10.0.0.9", "--database", "postgres"])
    (info,) = session.list_sessions()
    side = info.path.with_suffix(session.INFO_SUFFIX)
    assert side.exists()
    login.main(["--logout", "--session", info.handle])
    assert not side.exists()
    login.main(["--ip", "10.0.0.9", "--database", "postgres"])
    (info,) = session.list_sessions()
    info.path.unlink()                                          # 旧版清理会话时不认 .info:留下孤儿
    session.list_sessions()
    assert not info.path.with_suffix(session.INFO_SUFFIX).exists()


def test_the_info_file_is_not_a_session_yaml_key(api_home, capsys):
    """写进单独的 .info,不进会话 yaml:旧版读到不认识的键会拒绝整个会话(回滚时新旧混跑)。"""
    login.main(["--ip", "10.0.0.9", "--database", "postgres"])
    (info,) = session.list_sessions()
    text = info.path.read_text(encoding="utf-8")
    assert "version" not in text and "account" not in text
