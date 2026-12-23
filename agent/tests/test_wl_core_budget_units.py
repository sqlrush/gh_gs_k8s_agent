"""L0 · 预算(common/wl/budget.py):按会话与问题隔离、超出后的提示、窗口过期重置;设置(common/wl/settings.py)。"""
import dataclasses
import pathlib
import sys

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.wl import budget as B  # noqa: E402
from common.wl import settings as W  # noqa: E402

LIMITS = (3, 4, 2)


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))


def test_counts_and_left():
    b = B.load("s1", "", LIMITS, now=1000.0)
    b = B.take(b, "search", now=1000.0)
    b = B.take(B.load("s1", "", LIMITS, now=1001.0), "run", now=1001.0)
    again = B.load("s1", "", LIMITS, now=1002.0)
    assert again.left() == {"search_left": 2, "run_left": 3, "propose_left": 2}


def test_exhausted_message():
    b = B.load("s1", "", (0, 4, 2))
    with pytest.raises(B.BudgetExceeded) as exc:
        B.check(b, "search")
    assert "检索次数已用完" in str(exc.value) and "基于现有证据作答" in str(exc.value)


def test_runs_stop_at_limit():
    b = B.load("s1", "", LIMITS)
    for _ in range(4):
        B.check(b, "run")
        b = B.take(b, "run")
    with pytest.raises(B.BudgetExceeded):
        B.check(B.load("s1", "", LIMITS), "run")


def test_sessions_are_isolated():
    B.take(B.load("s1", "", LIMITS), "propose")
    B.take(B.load("s1", "", LIMITS), "propose")
    with pytest.raises(B.BudgetExceeded):
        B.check(B.load("s1", "", LIMITS), "propose")
    B.check(B.load("s2", "", LIMITS), "propose")


def test_ledgers_are_isolated():
    b = B.load("s1", "/x/evidence/k/L-20261216-1.json", LIMITS)
    for _ in range(3):
        b = B.take(b, "search")
    with pytest.raises(B.BudgetExceeded):
        B.check(B.load("s1", "L-20261216-1", LIMITS), "search")
    B.check(B.load("s1", "L-20261216-2", LIMITS), "search")


def test_window_expires():
    b = B.load("s1", "", LIMITS, now=1000.0)
    for i in range(3):
        b = B.take(b, "search", now=1000.0 + i)
    assert B.load("s1", "", LIMITS, now=1000.0 + 1799).remaining("search") == 0
    assert B.load("s1", "", LIMITS, now=1000.0 + 1800).remaining("search") == 3


def test_window_starts_at_first_use_not_last():
    b = B.take(B.load("s1", "", LIMITS, now=1000.0), "run", now=1000.0)
    B.take(B.load("s1", "", LIMITS, now=2500.0), "run", now=2500.0)
    assert B.load("s1", "", LIMITS, now=2900.0).remaining("run") == 4
    assert b.counts == (0, 1, 0)


def test_ledger_key_sanitized():
    assert B.ledger_key("../../etc/passwd") == "passwd"
    assert B.ledger_key("/a/b/L-1 x.json") == "L-1_x"
    assert B.ledger_key("") == ""


def test_take_returns_new_object():
    b = B.load("s1", "", LIMITS)
    nb = B.take(b, "search")
    assert b.counts == (0, 0, 0) and nb.counts == (1, 0, 0)


def test_unwritable_state_does_not_block(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("GSDB_HOME", str(blocker))
    nb = B.take(B.load("s1", "", LIMITS), "run")
    assert nb.counts == (0, 1, 0)


# ---------------------------------------------------------------- 开关

def test_settings_defaults():
    s = W.load({})
    assert (s.mode, s.budget, s.max_rows, s.proposal_display, s.proposal_dml, s.doubtful, s.inspect) == (
        "full", (3, 4, 2), 2000, "answer", "answer", "deny", False)
    assert s.create_user == "<工号>" and not s.warnings


@pytest.mark.parametrize("env,attr,value", [
    ({"GSDB_WL_MODE": "SEARCH"}, "mode", "search"), ({"GSDB_WL_BUDGET": "1,2,0"}, "budget", (1, 2, 0)),
    ({"GSDB_WL_BUDGET": "1，2，3"}, "budget", (1, 2, 3)), ({"GSDB_WL_MAX_ROWS": "500"}, "max_rows", 500),
    ({"GSDB_WL_DOUBTFUL": "allow"}, "allow_doubtful", True), ({"GSDB_WL_USER_ID": " 12345 "}, "create_user", "12345"),
    ({"GSDB_WL_PROPOSAL_DML": "ledger"}, "proposal_dml", "ledger"),
])
def test_settings_values(env, attr, value):
    assert getattr(W.load(env), attr) == value


@pytest.mark.parametrize("env", [{"GSDB_WL_MODE": "all"}, {"GSDB_WL_BUDGET": "3,4"}, {"GSDB_WL_MAX_ROWS": "-1"},
                                 {"GSDB_WL_MAX_ROWS": "9999999"}, {"GSDB_WL_DOUBTFUL": "maybe"}])
def test_bad_settings_fall_back_with_warning(env):
    s = W.load(env)
    assert s.warnings and dataclasses.replace(s, warnings=()) == W.load({})


@pytest.mark.parametrize("mode,allowed", [
    ("off", {"doctor", "proposals"}), ("search", {"search", "show", "doctor", "proposals"}),
    ("run", {"search", "show", "run", "doctor", "proposals"}), ("full", set(W.SUBCOMMANDS)),
])
def test_mode_table(mode, allowed):
    s = W.load({"GSDB_WL_MODE": mode})
    assert {c for c in W.SUBCOMMANDS if s.allowed(c)} == allowed
    assert all(s.refusal(c) for c in set(W.SUBCOMMANDS) - allowed)


@pytest.mark.parametrize("inspect,allowed", [("off", set()), ("propose", {"propose", "doctor"})])
def test_inspect_image(inspect, allowed):
    s = W.load({"INSPECT_HOME": "/opt/inspect", "GSDB_WL_INSPECT": inspect, "GSDB_WL_MODE": "full"})
    assert s.inspect and {c for c in W.SUBCOMMANDS if s.allowed(c)} == allowed


def test_load_does_not_modify_env():
    env = {"GSDB_WL_MODE": "run"}
    W.load(env)
    assert env == {"GSDB_WL_MODE": "run"}


_RESERVE = """
import sys
sys.path.insert(0, sys.argv[1])
from common.wl import budget as b
try:
    b.reserve(b.load("s1", "", (3, 4, 2)), "search")
except b.BudgetExceeded:
    sys.exit(3)
"""


def test_reserve_is_atomic_across_processes(tmp_path):
    """模型常在一步里并发发几条命令:几条同时查次数、同时记,不能都放过(原先后写的会盖掉先写的计数)。"""
    import os
    import subprocess
    env = {**os.environ, "GSDB_HOME": str(tmp_path)}
    procs = [subprocess.Popen([sys.executable, "-c", _RESERVE, str(AGENT)], env=env) for _ in range(8)]
    codes = [p.wait(timeout=60) for p in procs]
    assert sorted(codes) == [0, 0, 0, 3, 3, 3, 3, 3]


def test_reserve_uses_latest_counts_on_disk():
    stale = B.load("s1", "", LIMITS)
    B.reserve(B.load("s1", "", LIMITS), "propose")
    B.reserve(B.load("s1", "", LIMITS), "propose")
    with pytest.raises(B.BudgetExceeded):
        B.reserve(stale, "propose")                    # 手里的是旧计数,也按盘上的最新计数判


# ---------------------------------------------------------------- run 结果复用

def test_runcache_reuse_and_expiry():
    from common.wl import runcache as RC
    rows = [{"a": "1"}]
    RC.save("s1", "601", "x", {"db": "a"}, rows, "2026-12-16 10:00:00", now=1000.0)
    assert RC.load("s1", "601", "x", {"db": "a"}, now=1000.0 + 599) == (rows, "2026-12-16 10:00:00")
    assert RC.load("s1", "601", "x", {"db": "a"}, now=1000.0 + 600) is None
    assert RC.load("s1", "601", "x", {"db": "b"}, now=1000.0) is None
    assert RC.load("s2", "601", "x", {"db": "a"}, now=1000.0) is None
    assert RC.load("s1", "602", "x", {"db": "a"}, now=1000.0) is None


# ---------------------------------------------------------------- 当前问题的台账

def _latest(tmp_path, ik, ledger_id, age=0.0):
    import json as _json
    import os
    import time as _time
    folder = tmp_path / "evidence" / ik
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "latest.json"
    path.write_text(_json.dumps({"ledger_id": ledger_id}), encoding="utf-8")
    stamp = _time.time() - age
    os.utime(str(path), (stamp, stamp))
    return folder / ("%s.json" % ledger_id)


def test_without_ledger_counts_into_current_question(tmp_path):
    """命令没带 --ledger(直接执行、检索)时按这个实例最新首诊的台账计,与 record 自动补 --ledger 的执行同一份次数。"""
    ledger_path = _latest(tmp_path, "10.0.0.9__coredb", "20261217-101500-abc123")
    for _ in range(2):
        B.reserve(B.load("s1", str(ledger_path), LIMITS), "run")               # record 带台账路径
    for _ in range(2):
        B.reserve(B.load("s1", "", LIMITS, instance_key="10.0.0.9__coredb"), "run")   # 直接执行没带
    with pytest.raises(B.BudgetExceeded):
        B.reserve(B.load("s1", "", LIMITS, instance_key="10.0.0.9__coredb"), "run")
    assert B.current_ledger("10.0.0.9__coredb") == "20261217-101500-abc123"


def test_stale_or_missing_latest_falls_back_to_window(tmp_path):
    _latest(tmp_path, "10.0.0.9__coredb", "old-1", age=3 * 3600)
    assert B.current_ledger("10.0.0.9__coredb") == "" and B.current_ledger("nope") == "" and B.current_ledger("") == ""
    b = B.load("s1", "", LIMITS, instance_key="10.0.0.9__coredb")
    assert b.windowed and b.path.name == "s1-window.json"


@pytest.mark.parametrize("mode,allowed", [
    ("run", {"search", "show", "run", "doctor"}),
    ("full", {"search", "show", "run", "propose", "doctor"}),
    ("typo", set()),
])
def test_inspect_permission_is_independent(mode, allowed):
    cfg = W.load({"AGENT_ROLE": "inspect", "GSDB_WL_INSPECT": mode, "GSDB_WL_MODE": "off"})
    assert cfg.inspect
    assert {sub for sub in W.SUBCOMMANDS if not cfg.refusal(sub)} == allowed
    assert bool(cfg.warnings) == (mode == "typo")


def test_inspect_grant_requires_current_started_session_and_time(tmp_path, monkeypatch):
    from common.inspect import seed, workdir
    from common.evidence.ledger import save_ledger
    from common.wl import inspect_scope
    sid, handle, target = "sid_001", "abcdefgh2345", "db__app"
    monkeypatch.setenv("INSPECT_WORK", str(tmp_path))
    monkeypatch.setenv("INSPECT_SESSION_ID", sid)
    work = workdir.work_dir(tmp_path, sid)
    workdir.ensure(work)
    mark = seed.marker(work=str(work), session_id=sid, deadline_s=300)
    ledger, _ = seed.build(None, instance_key=target, handle=handle, env_summary="", query_text="检查",
                           started_s=1000, mark=mark)
    ref = str(save_ledger(ledger))
    state = dict(phase="started", ledger=ref, instance_key=target, handle=handle, deadline_s=300,
                 session=dict(id=sid, created_ms=1000000))
    def check(path=ref, who=handle, key=target, now=1005):
        return inspect_scope.active(path, who, key, now=now)
    with pytest.raises(ValueError):
        check()
    workdir.save_state(work, state)
    assert check() == ref and check(path="") == ref
    for values in (dict(path=ref + "x"), dict(who="abcdefgh2346"), dict(key="db__other"), dict(now=1255)):
        with pytest.raises(ValueError):
            check(**values)
    for change in (dict(phase="finished"), dict(session={"id": "prior"}), dict(handle="other"),
                   dict(instance_key="other"), dict(deadline_s=600), dict(ledger="")):
        workdir.save_state(work, dict(state, **change))
        with pytest.raises(ValueError):
            check()
    workdir.save_state(work, state)
    monkeypatch.setenv("INSPECT_SESSION_ID", "sid_other")
    with pytest.raises(ValueError):
        check()


def test_question_budget_does_not_reset_when_triage_creates_ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_EVIDENCE_TURN", "turn-A")
    limits = (3, 1, 2)
    before = B.load("session1", "", limits)
    B.reserve(before, "run")
    assert B.load("session1", "/evidence/current.json", limits).remaining("run") == 0
    assert B.load("session2", "/evidence/current.json", limits).remaining("run") == 1
    monkeypatch.setenv("GSDB_EVIDENCE_TURN", "turn-B")
    assert B.load("session1", "/evidence/current.json", limits).remaining("run") == 1
    monkeypatch.setenv("AGENT_ROLE", "inspect")
    assert B.load("session1", "/evidence/current.json", limits).path != B.load("session1", "", limits).path
