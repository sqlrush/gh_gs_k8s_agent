"""gaussdb-login:用户没指明实例时,--list / --status 让模型直接登录标「默认」的实例,不停下来问用户。"""
import importlib.util
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-login" / "scripts"
sys.path.insert(0, str(_ROOT))

from common import session  # noqa: E402
from common.config import InstanceAlias  # noqa: E402


def _load():
    spec = importlib.util.spec_from_file_location("login_default_under_test", _SCRIPTS / "login.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


login = _load()

MARKED = [InstanceAlias("demo-a", "10.9.9.1", "ordersdb", "备库"),
          InstanceAlias("demo-b", "10.9.9.2", "ordersdb", "主库(默认实例)")]
UNMARKED = [InstanceAlias("demo-a", "10.9.9.1", "ordersdb", "备库 1"),
            InstanceAlias("demo-b", "10.9.9.2", "ordersdb", "备库 2")]


@pytest.fixture
def no_session(monkeypatch):
    monkeypatch.delenv(session.ENV_HANDLE, raising=False)
    session.use(None)
    yield
    session.use(None)


def test_default_alias_is_the_one_marked_default_or_the_only_one():
    assert login._default_alias(MARKED).name == "demo-b"
    assert login._default_alias(UNMARKED[:1]).name == "demo-a"
    assert login._default_alias(UNMARKED) is None


def test_list_tells_to_log_into_the_default_without_asking():
    out = login._render_aliases(MARKED, [])
    assert "直接用 `--alias demo-b` 登录默认实例往下查" in out
    assert "回答里写一句用的是哪个实例" in out and "不要停下来问用户选哪个" in out
    assert "10.9.9.2" not in out                       # 清单仍不列实例 IP


def test_list_without_default_only_then_asks():
    out = login._render_aliases(UNMARKED, [])
    assert "没有标默认的，才问用户要连哪个" in out
    assert "直接用 `--alias" not in out


def test_status_not_logged_in_points_to_the_default(no_session, monkeypatch, capsys):
    monkeypatch.setattr(login.config, "instance_aliases", lambda: list(MARKED))
    assert login.main(["--status"]) == 0
    out = capsys.readouterr().out
    assert "本对话未登录" in out
    assert "直接用 `--alias demo-b` 登录默认实例往下查" in out and "不要停下来问用户选哪个" in out
    assert "10.9.9" not in out and "ordersdb" not in out


def test_status_without_aliases_stays_as_before(no_session, monkeypatch, capsys):
    monkeypatch.setattr(login.config, "instance_aliases", lambda: [])
    assert login.main(["--status"]) == 0
    out = capsys.readouterr().out
    assert "本对话未登录" in out and "默认" not in out
