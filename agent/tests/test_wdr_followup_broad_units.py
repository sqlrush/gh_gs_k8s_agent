"""WDR「给智能体的下一步」:DB time 判定为全体一起变慢时的第一步(纯函数,不连库;数值均为虚构)。

评测试跑发现:报告自己已经判了「全体一起变慢、单次全变长」(WDR_DBTIME_BROAD_SLOWDOWN),
下一步第 1 条却仍是「磁盘 IO 等待集中 → 元凶请求在 Top SQL 里按耗时和物理读找」并直接给物理读冠军的 sqltune 命令,
把模型带去调单条 SQL;而全体一起变慢多半是实例外的存储响应变慢。现在这时第 1 条先对比两窗口等待事件的
次数和单次耗时(gaussdb-waitevent 跨两个窗口时逐窗口列出),不先给 sqltune。其他判定保持原样。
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
from model import Finding, Severity, Window           # noqa: E402

_W = Window(begin_id=120, end_id=126, begin_ts="2026-03-02 09:00:00", end_ts="2026-03-02 10:00:00")
_HEADERS = ["sql_id", "calls", "elapsed_s", "cpu_s", "spill_MB", "物理读(块)", "占DB time%", "query"]
_ROWS = [["501", "9000", "800.00", "300.00", "0.00", "1200", "20.00", "SELECT …"],
         ["502", "40", "500.00", "20.00", "0.00", "880000", "12.50", "SELECT …"]]    # 物理读冠军是 502
_WAITEVENT = "python3 $GSDB_SKILLS_DIR/gaussdb-waitevent/scripts/waitevent.py --begin 114 --end 126"
_SQLTUNE_PHYS = "python3 $GSDB_SKILLS_DIR/gaussdb-sqltune/scripts/sqltune.py 502"
_LOCKWAIT = ("python3 $GSDB_SKILLS_DIR/gaussdb-lockwait/scripts/lockwait.py "
             "--from '2026-03-02 09:00' --to '2026-03-02 10:00'")


def _broad():
    return Finding("Top SQL", "WDR_DBTIME_BROAD_SLOWDOWN", Severity.NOTICE, "DB time 上升的来源", "×1.4", "≥+20%", "e")


def _source():
    return Finding("Top SQL", "WDR_DBTIME_RISE_SOURCE", Severity.NOTICE, "DB time 上升的来源", "×1.4", "≥+20%", "e",
                   sql_id="501")


def _skew(wait_class, pct=70):
    return Finding("Wait Events / Classes", "WDR_WAIT_CLASS_SKEW", Severity.WARN, "等待类倾斜",
                   "%s %d%%" % (wait_class, pct), ">60%", "e")


def _heavy():
    return Finding("Load Profile", "WDR_DBTIME_WAIT_HEAVY", Severity.WARN, "CPU 占 DB time", "15%", "<30%", "e")


def _cmds(steps):
    return [s.cmd for s in steps]


def test_broad_slowdown_makes_the_two_window_wait_comparison_the_first_step():
    steps = F.plan([_skew("IO_EVENT"), _broad()], _W, _HEADERS, _ROWS)
    first = steps[0]
    assert first.code == "WDR_DBTIME_BROAD_SLOWDOWN" and first.cmd == _WAITEVENT   # 上一窗口起点 = 120-(126-120)
    assert "次数持平、单次暴涨" in first.why and "存储侧" in first.why and "不要先去调单条 SQL" in first.why
    assert not any("sqltune" in c for c in _cmds(steps)), "全体一起变慢时不先给物理读冠军的 sqltune"


def test_broad_slowdown_also_silences_the_io_drill_of_wait_heavy():
    steps = F.plan([_broad(), _heavy(), _skew("IO_EVENT")], _W, _HEADERS, _ROWS)
    cmds = _cmds(steps)
    assert cmds[0] == _WAITEVENT and cmds.count(_WAITEVENT) == 1
    assert not any("sqltune" in c for c in cmds)
    assert not [s for s in steps if s.code in ("WDR_DBTIME_WAIT_HEAVY", "WDR_WAIT_CLASS_SKEW")]


def test_other_verdicts_keep_the_physical_read_drill():
    for findings in ([_skew("IO_EVENT")], [_source(), _skew("IO_EVENT")]):
        steps = F.plan(findings, _W, _HEADERS, _ROWS)
        assert _SQLTUNE_PHYS in _cmds(steps)
        assert not [s for s in steps if s.code == "WDR_DBTIME_BROAD_SLOWDOWN"]
        assert not any("waitevent.py --begin" in c for c in _cmds(steps))


def test_broad_slowdown_leaves_lock_waits_alone():
    cmds = _cmds(F.plan([_broad(), _skew("LOCK_EVENT")], _W, _HEADERS, _ROWS))
    assert cmds[0] == _WAITEVENT and _LOCKWAIT in cmds


def test_a_window_without_snapshot_ids_drops_the_step_instead_of_guessing():
    w = Window(begin_id="", end_id="", begin_ts="2026-03-02 09:00:00", end_ts="2026-03-02 10:00:00")
    steps = F.plan([_broad(), _skew("IO_EVENT")], w, _HEADERS, _ROWS)
    assert not [s for s in steps if s.code == "WDR_DBTIME_BROAD_SLOWDOWN"]
    assert not any("sqltune" in c for c in _cmds(steps)), "撤了第一步也不退回去给 sqltune"


def test_the_broad_step_goes_ahead_of_fetching_full_texts():
    fetch = [F.Step(code="WDR_FETCH", why="补取全文", cmd="python3 fetch.py 1", now_only=False)]
    steps = F.plan([_skew("LOCK_EVENT"), _broad()], _W, _HEADERS, _ROWS)
    out = F.ordered(fetch, steps)
    assert [s.code for s in out[:2]] == ["WDR_DBTIME_BROAD_SLOWDOWN", "WDR_FETCH"]
    assert len(out) == len(fetch) + len(steps)
    assert F.ordered(fetch, []) == fetch


def test_the_block_numbers_the_wait_comparison_first():
    text = F.render_plan(F.ordered([], F.plan([_broad(), _skew("IO_EVENT")], _W, _HEADERS, _ROWS)), 10.0)
    assert "1) DB time 判定为全体一起变慢" in text and "   " + _WAITEVENT in text


def test_the_wait_comparison_is_dispatched_to_the_waitevent_skill():
    steps = F.plan([_broad(), _skew("LOCK_EVENT")], _W, _HEADERS, _ROWS)
    plan = F.build_wdr_dispatch_plan(steps, session_handle="s1", env={"GSDB_FANOUT_MAX": "3"})
    skills = {b.command.split(" --session")[0]: b.skill for b in plan.branches}
    assert skills.get(_WAITEVENT) == "gaussdb-waitevent"
