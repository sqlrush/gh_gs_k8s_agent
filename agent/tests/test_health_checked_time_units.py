"""报告头「检查时间」用数据库的钟点(v1.6.1 r2)。假 runner,不连库。

**要钉死的事:** 原来取被测容器本机的 datetime.now()。现场 Pod 的时区可能和数据库不同,报告头和库里的时刻对不上,
模型容易被带偏。本次已取到库的钟点(事务与并发维取 health.live_counters 时带回的 now)就用它并注明「数据库时间」;
取不到时用 common/dbclock(登录建档时测得的偏移)推库的钟点;它也没有才用本机时间并注明「本机时间」。
口径文字与 lockwait、台账同一来源(dbclock.LABEL_DB / LABEL_LOCAL)。不新增中间件调用。
"""
from __future__ import annotations

import datetime
import json
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-health" / "scripts"

for _m in ("model", "thresholds", "util", "collectors", "report", "health", "aggregate", "render", "counters",
           "running_sql", "concurrency", "connapps", "wal"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import health  # noqa: E402
import report  # noqa: E402
from common import access, dbclock  # noqa: E402
from thresholds import default_thresholds  # noqa: E402

TH = default_thresholds()
DB_NOW = "2026-12-08 21:30:05"


class _Runner:
    def __init__(self, live=True):
        self.calls = []
        self.t = {"health.prepared_xacts": [{"cnt": "0"}],
                  "health.db_concurrency": [{"deadlocks": "0", "xact_commit": "5", "xact_rollback": "0"}]}
        if live:
            self.t["health.live_counters"] = [{"item": "now", "value": DB_NOW + ".123"},
                                              {"item": "xact_commit", "value": "10"},
                                              {"item": "xact_rollback", "value": "0"},
                                              {"item": "deadlocks", "value": "0"}]

    def run(self, name, params=None):
        self.calls.append(name)
        got = self.t.get(name)
        if got is None:
            raise access.QueryError("脚本 %s 未登记" % name)
        return got


def _ev(runner, include=("concurrency",)):
    return health.run_health(runner, list(include), [], 10, TH, sub_results=[])


def test_the_database_clock_is_used_when_it_was_read(monkeypatch):
    monkeypatch.setattr(health, "_clock", lambda: "1999-01-01 00:00:00")
    r = _Runner()
    ev = _ev(r)
    assert (ev.checked_at, ev.checked_clock) == (DB_NOW, "数据库时间")
    assert r.calls.count("health.live_counters") == 1, "不为钟点多调一次"
    assert "检查时间：%s（数据库时间）" % DB_NOW in report.render_health(ev)
    assert ev.to_dict()["checked_clock"] == "数据库时间" and ev.to_dict()["checked_at"] == DB_NOW


def test_without_a_database_clock_the_local_time_is_labelled(monkeypatch):
    monkeypatch.setattr(health, "_clock", lambda: "2026-12-08 13:30:05")
    ev = _ev(_Runner(live=False))
    assert (ev.checked_at, ev.checked_clock) == ("2026-12-08 13:30:05", "本机时间")
    assert "检查时间：2026-12-08 13:30:05（本机时间）" in report.render_health(ev)


def test_a_partial_run_without_the_concurrency_dimension_uses_the_local_time(monkeypatch):
    monkeypatch.setattr(health, "_clock", lambda: "2026-12-08 13:30:05")
    r = _Runner()
    r.t["health.overview"] = [{"cache_hit_pct": "99", "numbackends": "1", "max_conn": "100", "in_recovery": "f",
                               "oldest_xact_s": "0"}]
    ev = _ev(r, include=("overview",))
    assert ev.checked_clock == "本机时间" and "health.live_counters" not in r.calls


def test_checked_time_picks_the_first_dimension_with_a_clock():
    class _D:
        def __init__(self, raw):
            self.raw = raw
    assert health.checked_time([_D({}), _D({"db_now": DB_NOW})], "x") == (DB_NOW, "数据库时间")
    assert health.checked_time([_D({})], "x") == ("x", "本机时间")


# ---------------------------------------------------------------- 取不到 live_counters 时:登录时记下的偏移(dbclock)

def _local_ev(monkeypatch):
    monkeypatch.setattr(health, "_clock", lambda: "2026-12-08 13:30:05")
    return _ev(_Runner(live=False))


def test_labels_come_from_the_shared_clock_module():
    assert (health.DB_CLOCK, health.LOCAL_CLOCK) == (dbclock.LABEL_DB, dbclock.LABEL_LOCAL)


def test_without_live_counters_the_login_offset_gives_the_database_clock(monkeypatch):
    ev = _local_ev(monkeypatch)
    seen = []

    def fake_db_now(instance=None, **_kw):
        seen.append(instance)
        return datetime.datetime(2026, 12, 8, 21, 30, 7), dbclock.LABEL_DB
    monkeypatch.setattr(health.dbclock, "db_now", fake_db_now)
    got = health.with_db_clock(ev, "inst")
    assert (got.checked_at, got.checked_clock) == ("2026-12-08 21:30:07", "数据库时间") and seen == ["inst"]
    assert (ev.checked_at, ev.checked_clock) == ("2026-12-08 13:30:05", "本机时间"), "原证据包不改"
    assert "检查时间：2026-12-08 21:30:07（数据库时间）" in report.render_health(got)


def test_without_an_offset_either_the_local_time_stays_labelled(monkeypatch):
    ev = _local_ev(monkeypatch)
    monkeypatch.setattr(health.dbclock, "db_now",
                        lambda instance=None, **_kw: (datetime.datetime(2026, 12, 8, 13, 30, 9), dbclock.LABEL_LOCAL))
    got = health.with_db_clock(ev, None)
    assert (got.checked_at, got.checked_clock) == ("2026-12-08 13:30:05", "本机时间")


def test_the_clock_read_this_time_wins_over_the_login_offset(monkeypatch):
    monkeypatch.setattr(health, "_clock", lambda: "1999-01-01 00:00:00")
    ev = _ev(_Runner())

    def boom(*_a, **_kw):
        raise AssertionError("本次已取到库的 now,不该再查偏移")
    monkeypatch.setattr(health.dbclock, "db_now", boom)
    assert health.with_db_clock(ev, None) is ev and ev.checked_at == DB_NOW


def test_main_applies_the_fallback(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.delenv("GSDB_REPORTS_DIR", raising=False)
    r = _Runner(live=False)
    r.t["health.overview"] = [{"cache_hit_pct": "99", "numbackends": "1", "max_conn": "100", "in_recovery": "f",
                               "oldest_xact_s": "0"}]
    monkeypatch.setattr(health.access, "for_conn", lambda conn, timeout=None: r)
    monkeypatch.setattr(health.dbclock, "db_now",
                        lambda instance=None, **_kw: (datetime.datetime(2026, 12, 8, 21, 30, 7), dbclock.LABEL_DB))
    assert health.main(["-c", "fake", "--include", "overview", "--format", "json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["checked_at"], out["checked_clock"]) == ("2026-12-08 21:30:07", "数据库时间")
