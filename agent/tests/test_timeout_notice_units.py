"""经中间件访问时「--timeout N 不会生效」只在用户显式给了 --timeout 时出现(2026-12-01 v1.5.5,噪音报告 N4 漏网)。

Harbor 试跑:memanalyze 在 api 模式下每次都打印「--timeout 60 不会生效」—— 它的 --timeout 默认 60,取数层分不清
「用户要的」和「技能的默认值」。现在:技能自己的默认值走 access 的 default_timeout(只在直连时用、从不提示),
只有用户显式给的 --timeout 才当 timeout 传。这里守:
  1. 公共取数层:default_timeout 不触发提示、直连照用;显式 timeout 照旧提示;不传 default_timeout 的其余技能行为不变;
  2. memanalyze 端到端:api 模式不给 --timeout 不出这句,给了才出;直连不给仍是 60 秒;
  3. 防复发:任何技能的 --timeout 都不许带非 None 的默认值。
"""
import ast
import importlib.util
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import access  # noqa: E402
from common.config import Connection  # noqa: E402
from common.grmp import paths as grmp_paths  # noqa: E402

_NOTICE = "不会生效"


def _conn(driver: str) -> Connection:
    return Connection(name="c", type="opengauss", host="127.0.0.1", port=5433, database="d", user="u",
                      driver=driver, data_ip="127.0.0.1")


@pytest.fixture
def grmp_env(monkeypatch):
    monkeypatch.setenv("GRMP_AUTH_TOKEN", "x" * 32)
    monkeypatch.setenv(grmp_paths.PREFIX_ENV, grmp_paths.EXAMPLE_PREFIX)


# ---- 1. 公共取数层 --------------------------------------------------------------------------------
def test_skill_default_is_not_an_explicit_timeout_on_the_middleware_path(grmp_env, capsys):
    access.runner_for(_conn("grmp"), timeout=None, default_timeout=60)
    assert _NOTICE not in capsys.readouterr().err


def test_explicit_timeout_still_says_it_cannot_be_enforced(grmp_env, capsys):
    access.runner_for(_conn("grmp"), timeout=5, default_timeout=60)
    assert "--timeout 5 不会生效" in capsys.readouterr().err


def test_direct_runner_uses_the_skill_default_only_when_the_user_gave_none():
    assert access.runner_for(_conn("psycopg2"), timeout=None, default_timeout=60)._timeout == 60
    assert access.runner_for(_conn("psycopg2"), timeout=5, default_timeout=60)._timeout == 5


def test_other_skills_without_default_timeout_behave_as_before(grmp_env, capsys):
    """不传 default_timeout 的调用方(其余技能)与改动前一致:直连 30 秒,中间件只在显式给值时提示。"""
    assert access.runner_for(_conn("psycopg2"), timeout=None)._timeout == access.DEFAULT_SKILL_TIMEOUT_SECONDS
    access.runner_for(_conn("grmp"), timeout=None)
    assert _NOTICE not in capsys.readouterr().err
    access.runner_for(_conn("grmp"), timeout=7)
    assert "--timeout 7 不会生效" in capsys.readouterr().err


# ---- 2. memanalyze 端到端 -------------------------------------------------------------------------
_MEM = _ROOT / "skills" / "gaussdb-memanalyze" / "scripts"
_MEM_MODS = ("model", "thresholds", "util", "probe", "capability", "opclass", "collectors", "wlm",
             "opsnap", "opinfer", "oplayer", "trend", "render", "report", "memanalyze")


def _load_memanalyze():
    """同名模块(model / report / collectors …)别的技能也有:先清掉,再从 memanalyze 的目录加载。"""
    for name in _MEM_MODS:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(_MEM))
    spec = importlib.util.spec_from_file_location("memanalyze", _MEM / "memanalyze.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["memanalyze"] = mod
    spec.loader.exec_module(mod)
    return mod


def _run_memanalyze(monkeypatch, capsys, driver: str, extra=()):
    ma = _load_memanalyze()
    built = {}
    real = access.runner_for

    def spy(conn, *a, **k):
        runner = real(conn, *a, **k)
        built["timeout"] = getattr(runner, "_timeout", None)
        return runner

    def stop(*_a, **_k):
        raise ma.common.DBError("stop here")      # 取数之前就停:这里只看造取数器时的提示

    monkeypatch.setattr(access, "resolve", lambda name: _conn(driver))
    monkeypatch.setattr(access, "runner_for", spy)
    monkeypatch.setattr(ma.common.config, "resolved_name", lambda name: "c")
    monkeypatch.setattr(ma, "run_snapshot", stop)
    code = ma.main(["snapshot", "-c", "c", *extra])
    return code, capsys.readouterr().err, built


def test_memanalyze_on_the_middleware_without_timeout_says_nothing(grmp_env, monkeypatch, capsys):
    code, err, _b = _run_memanalyze(monkeypatch, capsys, "grmp")
    assert code == 1 and "stop here" in err
    assert _NOTICE not in err and "--timeout" not in err


def test_memanalyze_on_the_middleware_with_timeout_says_it_once(grmp_env, monkeypatch, capsys):
    _code, err, _b = _run_memanalyze(monkeypatch, capsys, "grmp", ("--timeout", "5"))
    assert err.count("--timeout 5 不会生效") == 1


def test_memanalyze_direct_keeps_its_60_second_default(monkeypatch, capsys):
    _code, err, built = _run_memanalyze(monkeypatch, capsys, "psycopg2")
    assert built["timeout"] == 60 and _NOTICE not in err
    _code, _err, built = _run_memanalyze(monkeypatch, capsys, "psycopg2", ("--timeout", "9"))
    assert built["timeout"] == 9


# ---- 3. 防复发 ------------------------------------------------------------------------------------
def _timeout_defaults(path: pathlib.Path):
    """一个脚本里所有 add_argument(…, "--timeout", …) 的 default(没写 default 记 None)。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "add_argument"):
            continue
        if not any(isinstance(a, ast.Constant) and a.value == "--timeout" for a in node.args):
            continue
        default = next((k.value for k in node.keywords if k.arg == "default"), None)
        yield node.lineno, default


def test_no_skill_gives_timeout_a_non_none_default():
    """--timeout 带默认值,api 模式下每次都会被当成「用户显式要的超时」去提示。技能要默认值走 default_timeout。"""
    offenders = []
    for path in sorted((_ROOT / "skills").glob("gaussdb-*/scripts/*.py")):
        for lineno, default in _timeout_defaults(path):
            if not (default is None or (isinstance(default, ast.Constant) and default.value is None)):
                offenders.append("%s:%d" % (path.relative_to(_ROOT).as_posix(), lineno))
    assert not offenders, "这些 --timeout 带了默认值(api 模式会每次提示「不会生效」):%s" % offenders
