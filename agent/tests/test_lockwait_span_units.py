"""lockwait 此刻模式的取数范围与空结果的一句话结论(2026-12-01 v1.5.5)。

此刻模式只调 lockwait.pairs / lockwait.chain 两条,不碰任何 ASP 脚本。时段回看(--from/--to,只读落表的 gs_asp)
另见 test_lockwait_hist_units.py。
空结果(降噪 N9):文字给一句「此刻没有锁等待与阻塞链(检查于 HH:MM:SS)」并指长事务的去处;JSON 加 summary。
"""
import json
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-lockwait" / "scripts"
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_SCRIPTS))

import lockwait  # noqa: E402

CHECKED = "2026-12-01 10:21:05"


class _Recorder:
    """假 runner:记下调过的每条脚本名;此刻模式只认 pairs / chain 两条。"""

    def __init__(self, pairs=(), edges=()):
        self.calls = []
        self._data = {lockwait.PAIRS_SCRIPT: list(pairs), lockwait.CHAIN_SCRIPT: list(edges)}

    def run(self, script, values=None):
        self.calls.append(script)
        if script not in self._data:
            raise AssertionError("没料到的脚本 %s" % script)
        return self._data[script]


@pytest.fixture()
def runner(monkeypatch):
    r = _Recorder()
    monkeypatch.setattr(lockwait.access, "for_conn", lambda *a, **k: r)
    monkeypatch.setattr(lockwait, "_clock", lambda instance=None: (CHECKED, lockwait.DB_CLOCK))
    return r


# ---------------------------------------------------------------- 此刻模式的取数范围

def test_to_without_from_is_still_an_argument_error(capsys):
    with pytest.raises(SystemExit) as exc:
        lockwait.main(["--to", "2026-10-21 18:52"])
    assert exc.value.code == 2


def test_current_mode_runs_only_pairs_and_chain(runner, capsys):
    for fmt in ("markdown", "json"):
        assert lockwait.main(["-c", "og", "--format", fmt]) == 0
    assert runner.calls == ["lockwait.pairs", "lockwait.chain"] * 2
    assert not [s for s in runner.calls if "asp" in s]


# ---------------------------------------------------------------- 此刻模式的空结果(N9)

def test_empty_markdown_is_one_sentence_with_the_check_time(runner, capsys):
    assert lockwait.main(["-c", "og"]) == 0
    out = capsys.readouterr().out
    assert "此刻没有锁等待与阻塞链（检查于 10:21:05，数据库时间）。" in out
    assert lockwait.XACT_HINT in out and "健康检查的事务维" in out


def test_empty_json_has_a_summary_and_the_check_time(runner, capsys):
    assert lockwait.main(["-c", "og", "--format", "json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["findings"] == []
    assert d["summary"] == "此刻没有锁等待与阻塞链（检查于 10:21:05，数据库时间）。" + lockwait.XACT_HINT
    assert d["checked_at"] == CHECKED


def test_edges_without_pairs_do_not_claim_there_is_no_chain(monkeypatch):
    monkeypatch.setattr(lockwait, "_clock", lambda instance=None: (CHECKED, lockwait.DB_CLOCK))
    rep = lockwait.collect(_Recorder(edges=[{"sessionid": "3", "block_sessionid": "2"}]), limit=20)
    s = lockwait.summary(rep)
    assert "没有锁等待与阻塞链" not in s and "1 条等待边" in s and "10:21:05" in s
    assert s in lockwait.render_markdown(rep)


def test_summary_with_blocking_counts_pairs_and_waiters(monkeypatch, capsys):
    pair = dict(waiter_pid="1002", waiter_sessionid="2260", waiter_mode="AccessShareLock", holder_pid="1001",
                holder_sessionid="2259", holder_mode="AccessExclusiveLock", locktype="relation",
                lock_object="public.t", locktag="t1", waiter_wait_s="4.0", holder_state="active",
                holder_query="LOCK TABLE t IN ACCESS EXCLUSIVE MODE")
    r = _Recorder(pairs=[pair], edges=[{"sessionid": "2260", "block_sessionid": "2259"}])
    monkeypatch.setattr(lockwait.access, "for_conn", lambda *a, **k: r)
    monkeypatch.setattr(lockwait, "_clock", lambda instance=None: (CHECKED, lockwait.DB_CLOCK))
    assert lockwait.main(["-c", "og", "--format", "json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["findings"] and d["summary"] == "此刻有 1 对阻塞关系，涉及 1 个等待会话（检查于 10:21:05，数据库时间）。"


def test_report_without_check_time_says_so():
    assert "时间未记录" in lockwait.empty_sentence(lockwait.LockReport())
