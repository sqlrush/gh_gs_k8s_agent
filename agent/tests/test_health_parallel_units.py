"""健康检查提速(v1.6.1 r2):子 skill 子进程并行、与本地维度同时跑;同一条会话快照只取一次。

评测试跑里备库全量体检要一分多钟:三个子 skill 子进程一个接一个跑完,本地各维度再接着跑。
钉住:并行之后结果顺序、失败记法、发现的排序与原来逐个跑完全一样;缓存只认快照类脚本,采样类(WAL 速率)不缓存。
假 runner / 假子进程,不连库。
"""
from __future__ import annotations

import pathlib
import sys
import threading
import time

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-health" / "scripts"

for _m in ("model", "thresholds", "util", "collectors", "report", "aggregate", "render", "wal", "walslots",
           "replseg", "running_sql", "replblock", "snaprunner", "concurrency", "health", "counters"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import aggregate  # noqa: E402
import health  # noqa: E402
import model  # noqa: E402
import snaprunner  # noqa: E402
from common import access  # noqa: E402
from thresholds import default_thresholds  # noqa: E402

TH = default_thresholds()


@pytest.fixture(autouse=True)
def _quiet_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.delenv("GSDB_USER_ID", raising=False)
    monkeypatch.delenv("GSDB_REPORTS_DIR", raising=False)


def _fake_sub(delay, fail=()):
    seen = []

    def run(skill, conn, timeout, runner=None):
        seen.append((skill, threading.current_thread().name))
        time.sleep(delay)
        if skill in fail:
            return aggregate.SubSkillResult(skill=skill, ok=False, error="boom")
        f = model.Finding("Locks", "X_" + skill, model.Severity.NOTICE, skill, "1", ">0", "ev")
        return aggregate.SubSkillResult(skill=skill, ok=True, findings=[f])
    return run, seen


def test_sub_skills_run_at_the_same_time_and_keep_their_order(monkeypatch):
    run, seen = _fake_sub(0.4)
    monkeypatch.setattr(aggregate, "run_sub_skill", run)
    t0 = time.monotonic()
    results = aggregate.collect_all("og", None)
    wall = time.monotonic() - t0
    assert [r.skill for r in results] == list(aggregate.SUB_SKILLS)
    assert wall < 0.4 * len(aggregate.SUB_SKILLS) * 0.75, "并行:墙钟约等于最慢的一路,不是几路之和(%.2fs)" % wall
    assert len({name for _s, name in seen}) == len(aggregate.SUB_SKILLS)


def test_start_all_returns_at_once_and_a_failure_stays_a_failure(monkeypatch):
    run, _ = _fake_sub(0.3, fail=("gaussdb-waitevent",))
    monkeypatch.setattr(aggregate, "run_sub_skill", run)
    t0 = time.monotonic()
    pending = aggregate.start_all("og", 30)
    assert time.monotonic() - t0 < 0.2, "立即返回,子进程在后台跑"
    results = pending.results()
    by = {r.skill: r for r in results}
    assert by["gaussdb-waitevent"].ok is False and by["gaussdb-waitevent"].error == "boom"
    assert by["gaussdb-lockwait"].ok and by["gaussdb-vacuum"].ok


def test_empty_pending_has_no_results():
    assert aggregate.Pending().results() == []


def test_start_all_goes_through_collect_all_so_tests_and_callers_can_replace_it(monkeypatch):
    """不少单测整体替换 aggregate.collect_all 免得起真子进程;start_all 必须走它。"""
    monkeypatch.setattr(aggregate, "collect_all", lambda conn, timeout: ["fake", conn, timeout])
    assert aggregate.start_all("og", 7).results() == ["fake", "og", 7]


def test_main_collects_local_dimensions_while_sub_skills_run(monkeypatch):
    """main:子 skill 在后台跑的同时采本地维度 —— 子 skill 结束前本地维度已开始取数。"""
    order = []
    release = threading.Event()

    def slow_collect_all(conn, timeout):
        order.append("subs-start")
        release.wait(2)
        order.append("subs-end")
        return []

    class _Runner(_Tables):
        def run(self, name, params=None):
            if not order or order[-1] != "local":
                order.append("local")
            release.set()
            return super().run(name, params)

    monkeypatch.setattr(health.access, "for_conn", lambda conn, timeout=None: _Runner(_local_tables()._t))
    monkeypatch.setattr(health.aggregate, "collect_all", slow_collect_all)
    health.main(["-c", "fake", "--format", "json"])
    assert order.index("local") < order.index("subs-end"), order


class _Tables:
    def __init__(self, tables):
        self._t = dict(tables)
        self.calls = []
        self.found = ["marker"]

    def run(self, name, params=None):
        self.calls.append(name)
        got = self._t.get(name)
        if isinstance(got, Exception):
            raise got
        if got is None:
            raise access.QueryError("脚本 %s 未登记" % name)
        return got


def _local_tables():
    return _Tables({"health.overview": [{"cache_hit_pct": "90", "numbackends": "10", "max_conn": "1000",
                                         "in_recovery": "0", "oldest_xact_s": "0"}],
                    "health.live_counters": [{"item": "xact_commit", "value": "100"},
                                             {"item": "xact_rollback", "value": "0"},
                                             {"item": "deadlocks", "value": "2"}],
                    "health.prepared_xacts": [{"cnt": "0"}]})


def test_merging_sub_results_afterwards_is_the_same_as_before():
    run, _ = _fake_sub(0)
    subs = [run(s, "og", None) for s in aggregate.SUB_SKILLS]
    subs[1] = aggregate.SubSkillResult(skill=subs[1].skill, ok=False, error="x")
    whole = health.run_health(_local_tables(), ["overview", "concurrency"], [], 10, TH, sub_results=subs)
    local = health.collect_local(_local_tables(), ["overview", "concurrency"], [], 10, TH)
    merged = health.with_sub_results(local, subs)
    key = [(f.code, f.metric) for f in whole.findings]
    assert key == [(f.code, f.metric) for f in merged.findings] and whole.overall == merged.overall
    assert "X_gaussdb-waitevent" not in {c for c, _m in key}, "失败的子 skill 不并发现"
    assert [f.code for f in local.findings] == ["CACHE_LOW", "DEADLOCKS"], "本地发现照常、按严重度排好"


# ================================================================ 会话快照只取一次

def test_snapshot_scripts_are_fetched_once_and_copied():
    inner = _Tables({"health.long_xact": [{"pid": "1"}]})
    r = snaprunner.SnapshotRunner(inner)
    a = r.run("health.long_xact", {"limit": 200})
    a[0]["pid"] = "changed"
    b = r.run("health.long_xact", {"limit": "200"})
    assert b == [{"pid": "1"}] and inner.calls == ["health.long_xact"], "同参数取一次,一维改了行不影响另一维"
    r.run("health.long_xact", {"limit": 10})
    assert inner.calls == ["health.long_xact"] * 2, "参数不同照常取"


def test_sampled_scripts_are_never_cached():
    inner = _Tables({"health.xlog_position": [{"lsn": "1"}]})
    r = snaprunner.SnapshotRunner(inner)
    r.run("health.xlog_position")
    r.run("health.xlog_position")
    assert inner.calls == ["health.xlog_position"] * 2, "WAL 速率要隔几秒取两次,缓存了速率恒为 0"


def test_errors_are_not_cached_and_attributes_pass_through():
    inner = _Tables({"health.long_xact": access.QueryError("超时")})
    r = snaprunner.SnapshotRunner(inner)
    for _ in range(2):
        try:
            r.run("health.long_xact", {"limit": 1})
        except access.QueryError:
            pass
    assert inner.calls == ["health.long_xact"] * 2
    assert r.found == ["marker"], "found 等属性原样透传(白名单没对齐那一节要读)"
