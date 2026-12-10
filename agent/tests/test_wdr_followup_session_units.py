"""WDR「给智能体的下一步」:api 模式把登录句柄直接填进生成的命令(纯函数,不连库;取值均为虚构)。

评测复核发现:下一步里的命令只在段首提醒「api 模式记得带 --session」,模型多半整条照抄,
不带句柄会按未登录被拒。现在 collect 带着 --session 调用时,区块里每条命令都直接带上同一个句柄。
"""
from __future__ import annotations

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-wdr" / "scripts"

for _m in ("followup", "model", "thresholds", "util", "wdr_culprit", "wdr_timemodel", "wdr_topsql"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import followup as F                                  # noqa: E402

_WAIT = "python3 $GSDB_SKILLS_DIR/gaussdb-waitevent/scripts/waitevent.py --begin 7 --end 9"
_FETCH = "python3 $GSDB_SKILLS_DIR/gaussdb-sqlfetch/scripts/sqlfetch.py 42"


def _steps():
    return [F.Step(code="X", why="对比两窗口", cmd=_WAIT, now_only=False),
            F.Step(code="", why="补取全文", cmd=_FETCH, now_only=False)]


def test_handle_appended_to_every_command():
    out = F.with_session(_steps(), "h-abc")
    assert [s.cmd for s in out] == [_WAIT + " --session h-abc", _FETCH + " --session h-abc"]


def test_original_steps_untouched():
    steps = _steps()
    F.with_session(steps, "h-abc")
    assert [s.cmd for s in steps] == [_WAIT, _FETCH]


def test_no_handle_keeps_commands():
    assert [s.cmd for s in F.with_session(_steps(), "")] == [_WAIT, _FETCH]
    assert [s.cmd for s in F.with_session(_steps(), "  ")] == [_WAIT, _FETCH]


def test_existing_session_not_duplicated():
    steps = [F.Step(code="", why="w", cmd=_WAIT + " --session old", now_only=False)]
    assert F.with_session(steps, "h-abc")[0].cmd == _WAIT + " --session old"


def test_handle_is_shell_quoted():
    out = F.with_session(_steps()[:1], "a b")
    assert out[0].cmd.endswith("--session 'a b'")


def test_rendered_block_and_dispatch_carry_handle_once():
    steps = F.with_session(_steps(), "h-abc")
    text = F.render_plan(steps, 0.0)
    assert "   " + _WAIT + " --session h-abc" in text
    plan = F.build_wdr_dispatch_plan(steps, session_handle="h-abc", env={"GSDB_FANOUT_MAX": "3"})
    assert all(br.command.count("--session") == 1 for br in plan.branches)
