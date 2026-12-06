"""技能单测的公共设置。

中间件接口路径前缀是部署配置(GRMP_PATH_PREFIX,common/grmp/paths.py),代码里没有默认值。
单测统一用样例前缀 —— 客户端与模拟中间件读同一个变量,两边一致;要测「没配」的用例自己 delenv。
"""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from common.grmp import paths as _grmp_paths  # noqa: E402


@pytest.fixture(autouse=True)
def _grmp_path_prefix(monkeypatch):
    monkeypatch.setenv(_grmp_paths.PREFIX_ENV, _grmp_paths.EXAMPLE_PREFIX)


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
