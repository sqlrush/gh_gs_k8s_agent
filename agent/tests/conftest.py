"""技能单测的公共设置。

中间件接口路径前缀是部署配置(GRMP_PATH_PREFIX,common/grmp/paths.py),代码里没有默认值。
单测统一用样例前缀 —— 客户端与模拟中间件读同一个变量,两边一致;要测「没配」的用例自己 delenv。
"""
import functools
import pathlib
import sys
import types

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.append(str(pathlib.Path(__file__).resolve().parent))      # 有些用例借用别的测试文件里的构造函数(from test_x import …)

from common.grmp import paths as _grmp_paths  # noqa: E402


@pytest.fixture(autouse=True)
def _grmp_path_prefix(monkeypatch):
    monkeypatch.setenv(_grmp_paths.PREFIX_ENV, _grmp_paths.EXAMPLE_PREFIX)


_SKILLS = str(pathlib.Path(__file__).resolve().parents[1] / "skills")


@functools.lru_cache(maxsize=None)
def _sibling_modules(test_module):
    """测试文件顶层 import 进来的技能脚本模块:{模块名: 模块}。"""
    return {m.__name__: m for m in vars(test_module).values()
            if isinstance(m, types.ModuleType) and (getattr(m, "__file__", None) or "").startswith(_SKILLS)}


@pytest.fixture(autouse=True)
def _own_sibling_modules(request, monkeypatch):
    """各技能都有自己的 model.py、report.py,在 sys.modules 里同名、后导入的顶掉先导入的。被测代码在函数里再 import 时,
    拿到谁的取决于哪个测试文件先跑:单进程按字母序碰巧对,并行分发时就时红时绿。这里在每条用例期间换回本文件自己那份。"""
    mods = _sibling_modules(request.module)
    for name, mod in mods.items():
        monkeypatch.setitem(sys.modules, name, mod)
    if mods:
        own = list(dict.fromkeys(str(pathlib.Path(m.__file__).parent) for m in mods.values()))
        monkeypatch.setattr(sys, "path", own + [p for p in sys.path if p not in own])


@pytest.fixture
def assert_discarded_action():
    """核对错误建议从正向处置剔除、留有原文，同时保留确证结论。"""
    import json

    def check(submission, fragment):
        assert submission.result.ok and submission.judgment.status == "confirmed", submission.result.violations
        assert not submission.result.must_degrade
        assert all(fragment not in act.text for act in submission.judgment.actions)
        quoted = json.dumps(fragment, ensure_ascii=False)[1:-1]
        assert any(c.field.startswith("actions") and (fragment in c.original or quoted in c.original)
                   and not c.replacement for c in submission.corrections)
    return check
