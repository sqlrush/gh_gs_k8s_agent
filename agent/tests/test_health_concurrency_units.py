"""事务与并发维度改取全实例合计(concurrency.py,v1.6.1 r2)。假 runner,不连库。

**要钉死的事:** 原来只取 health.db_concurrency(WHERE datname=current_database()),中间件默认连 postgres 库,
取到的只是 postgres 库自己那一行 —— 业务库每秒都在回滚、自启动以来有过死锁,报告仍写「死锁 0、回滚率 0.0%」,
还标着「当前实例的本库」。下面钉死:先取已交付白名单里的 health.live_counters(全实例各库合计,与时段体检同口径),
照实写「分不出是哪个库」;取不到才退回单库并照实写口径;换口径后「距上次新增」不拿两种口径的累计值相减;
r2 白名单冻结 —— 不用交付白名单之外的脚本。
"""
from __future__ import annotations

import json
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-health" / "scripts"

for _m in ("model", "thresholds", "util", "collectors", "report", "health", "aggregate",
           "render", "counters", "running_sql", "concurrency"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import collectors  # noqa: E402
import concurrency  # noqa: E402
import counters  # noqa: E402
import health  # noqa: E402
from common import access, reports  # noqa: E402
from model import HealthEvidence  # noqa: E402
from thresholds import default_thresholds  # noqa: E402

CONN = "api/10-0-0-9-postgres"
TH = default_thresholds()


class _Runner:
    """只回答登记过的脚本;值是行列表或要抛的异常,没登记的抛 QueryError(与白名单没有这条一样)。"""

    def __init__(self, tables):
        self.tables = dict(tables)
        self.calls = []

    def run(self, name, params=None):
        self.calls.append(name)
        got = self.tables.get(name)
        if isinstance(got, Exception):
            raise got
        if got is None:
            raise access.QueryError("脚本 %s 未登记" % name)
        return got


def _live(commit, rollback, deadlocks):
    """health.live_counters 的 item / value 行(本维度要的三项,外加几项无关的)。"""
    vals = {"now": "2026-12-08 10:00:00", "xact_commit": commit, "xact_rollback": rollback, "deadlocks": deadlocks,
            "blks_hit": 99, "db_time_us": 1}
    return [{"item": k, "value": str(v)} for k, v in vals.items()]


# 监控连 postgres 库、提交很多从不回滚;业务库一直在回滚、有过死锁 —— 合计里都在
def _totals_runner(commit=952000, rollback=8010, deadlocks=4, **extra):
    return _Runner(dict({"health.live_counters": _live(commit, rollback, deadlocks),
                         "health.prepared_xacts": [{"cnt": "0"}]}, **extra))


def _row(d, label):
    return next((r[1] for r in d.rows if r[0] == label), None)


def _codes(d):
    return [f.code for f in d.findings]


# ---------------------------------------------------------------- 全实例合计

def test_totals_are_instance_wide_not_the_postgres_row():
    r = _totals_runner()
    d = collectors.collect_concurrency(r, TH, 10)
    assert d.available and "health.db_concurrency" not in r.calls
    assert _row(d, "deadlocks") == "4"
    assert _row(d, "commit/rollback").startswith("952000/8010（全实例合计，不分库")
    scope = _row(d, counters.SCOPE_ROW)
    assert scope.startswith(counters.SCOPE_TEXT[counters.SCOPE_INSTANCE]) and "分不出是哪个库" in scope
    assert "本库" not in " ".join(str(x[1]) for x in d.rows), "不再说成「当前实例的本库」"
    assert d.raw == {"deadlocks": 4, "xact_commit": 952000, "xact_rollback": 8010, "scope": counters.SCOPE_INSTANCE,
                     "db_now": "2026-12-08 10:00:00"}, "顺带带回库的钟点(报告头「检查时间」用)"


def test_headline_says_instance_wide_and_gives_the_rollback_count():
    d = collectors.collect_concurrency(_totals_runner(), TH, 10)
    assert d.headline == "全实例各库合计（分不出是哪个库）：死锁 4、回滚率 0.8%（回滚 8010 次）、2PC 0"


def test_deadlock_finding_says_it_cannot_name_the_database_and_points_at_the_parser():
    d = collectors.collect_concurrency(_totals_runner(), TH, 10)
    f = next(f for f in d.findings if f.code == "DEADLOCKS")
    assert f.value == "4" and "分不出是哪个库" in f.evidence
    assert "deadlock detected" in f.evidence and "--deadlock-log" in f.evidence


def test_a_high_instance_rollback_rate_is_reported():
    d = collectors.collect_concurrency(_Runner({"health.live_counters": _live(1000, 400, 0)}), TH, 10)
    f = next(f for f in d.findings if f.code == "ROLLBACK_HIGH")
    assert f.metric == "全实例合计的事务回滚率" and f.value.startswith("28.6%") and "超时被取消" in f.evidence
    assert "DEADLOCKS" not in _codes(d)
    assert _row(d, "prepared 2PC") is None, "2PC 脚本取不到时这一项不出"


def test_no_rollbacks_no_findings_and_a_plain_headline():
    d = collectors.collect_concurrency(_totals_runner(100, 0, 0), TH, 10)
    assert _codes(d) == []
    assert d.headline == "全实例各库合计（分不出是哪个库）：死锁 0、回滚率 0.0%、2PC 0"


def test_load_totals_needs_all_three_counters():
    assert concurrency.load_totals(_live(5, 1, 0))[0] == concurrency.XactStat(commit=5, rollback=1, deadlocks=0,
                                                                              at="2026-12-08 10:00:00")
    x, why = concurrency.load_totals([r for r in _live(5, 1, 0) if r["item"] != "deadlocks"])
    assert x is None and "缺提交 / 回滚 / 死锁" in why
    assert concurrency.load_totals([])[0] is None


def test_only_delivered_scripts_are_used():
    """r2 白名单冻结在已交付的那些条:本维度只用交付白名单里的脚本。"""
    sql = (_ROOT.parent / "docs" / "delivery" / "scripts.sql").read_text(encoding="utf-8")
    for name in (concurrency.TOTALS_SCRIPT, concurrency.FALLBACK_SCRIPT, "health.prepared_xacts"):
        assert "'%s'" % name in sql, name
    assert "perf.db_stat" not in (_SCRIPTS / "concurrency.py").read_text(encoding="utf-8")


# ---------------------------------------------------------------- 退回单库

def test_falls_back_to_the_current_database_and_says_so():
    r = _Runner({"health.db_concurrency": [{"deadlocks": "0", "xact_commit": "100", "xact_rollback": "0"}],
                 "health.prepared_xacts": [{"cnt": "0"}]})
    d = collectors.collect_concurrency(r, TH, 10)
    assert r.calls[:2] == ["health.live_counters", "health.db_concurrency"]
    scope = _row(d, counters.SCOPE_ROW)
    assert scope.startswith("当前连接的那一个库") and "不是全实例" in scope and "health.live_counters" in scope
    assert "未登记" in scope, "取不到的原因要写出来"
    assert "只是当前连接的那一个库" in _row(d, "commit/rollback")
    assert d.headline.startswith("只是当前连接的那一个库") and d.raw["scope"] == counters.SCOPE_DATABASE


def test_totals_missing_a_counter_also_fall_back():
    rows = [x for x in _live(1, 1, 1) if x["item"] != "deadlocks"]
    r = _Runner({"health.live_counters": rows,
                 "health.db_concurrency": [{"deadlocks": "2", "xact_commit": "9", "xact_rollback": "1"}]})
    d = collectors.collect_concurrency(r, TH, 10)
    assert d.raw["scope"] == counters.SCOPE_DATABASE and "缺提交 / 回滚 / 死锁" in _row(d, counters.SCOPE_ROW)
    f = next(f for f in d.findings if f.code == "DEADLOCKS")
    assert "其他库的死锁不在里面" in f.evidence


def test_both_scripts_failing_degrades_the_dimension():
    r = _Runner({"health.db_concurrency": access.QueryError("连不上")})
    d = collectors.collect_concurrency(r, TH, 10)
    assert d.available is False and "连不上" in d.note


# ---------------------------------------------------------------- 口径与「距上次新增」

@pytest.fixture
def archive_dir(monkeypatch, tmp_path):
    monkeypatch.setenv(reports.ENV_DIR, str(tmp_path))
    return tmp_path / "health" / reports.instance_key(CONN)


def _ev(runner):
    d = collectors.collect_concurrency(runner, TH, 10)
    return HealthEvidence(conn=CONN, dims=[d], findings=list(d.findings))


def test_a_single_database_baseline_is_not_subtracted_from_instance_totals(archive_dir):
    """旧版留下的基线是单库口径:全实例合计减它,业务库历来的死锁全成了「新增」。要说口径变了、给不出。"""
    counters.save(archive_dir / counters.BASELINE_NAME, "20261208T010000Z",
                  {"deadlocks": 0, "xact_commit": 800000, "xact_rollback": 0})
    ev = _ev(_totals_runner())
    note = health.annotate_counters(ev, CONN, full_run=True)
    row = _row(ev.dims[0], "deadlocks 距上次新增")
    assert row.startswith("给不出") and "口径" in row and "不能相减" in row
    assert "口径" in note and "已留基线" in note
    saved = json.loads((archive_dir / counters.BASELINE_NAME).read_text(encoding="utf-8"))
    assert saved["scope"] == counters.SCOPE_INSTANCE and saved["counters"]["deadlocks"] == 4


def test_the_next_instance_run_gives_the_delta(archive_dir):
    health.annotate_counters(_ev(_totals_runner()), CONN, full_run=True)
    ev = _ev(_totals_runner(952500, 8020, 6))
    health.annotate_counters(ev, CONN, full_run=True)
    assert _row(ev.dims[0], "deadlocks 距上次新增") == "2（累计 6）"


def test_an_old_archived_report_is_another_scope(archive_dir):
    """没有基线文件、上一份存档报告是旧版(没有「统计口径」那一行):说口径变了,不说「第一次」。"""
    reports.archive("health", {"dims": [{"dimension": counters.REPORT_DIM, "available": True,
                                         "rows": [["deadlocks", "0"], ["commit/rollback", "800000/0（…）"]]}]},
                    now="20261208T010000Z", instance=CONN)
    vals, _, why = counters.load_baseline(archive_dir / counters.BASELINE_NAME, counters.SCOPE_INSTANCE)
    assert vals == {} and counters.is_scope_change(why) and "第一次" not in why
    vals, _, why = counters.load_baseline(archive_dir / counters.BASELINE_NAME)
    assert vals["xact_commit"] == 800000, "单库口径照旧能用它"


def test_a_new_archived_report_carries_its_scope(archive_dir):
    d = collectors.collect_concurrency(_totals_runner(), TH, 10)
    reports.archive("health", {"dims": [{"dimension": counters.REPORT_DIM, "available": True, "rows": d.rows}]},
                    now="20261208T010000Z", instance=CONN)
    vals, at, why = counters.load_from_reports(archive_dir, counters.SCOPE_INSTANCE)
    assert why == "" and at == "20261208T010000Z"
    assert vals == {"deadlocks": 4, "xact_commit": 952000, "xact_rollback": 8010}
    assert counters.is_scope_change(counters.load_from_reports(archive_dir)[2])


def test_a_baseline_without_a_scope_is_the_single_database_scope(tmp_path):
    p = tmp_path / counters.BASELINE_NAME
    p.write_text(json.dumps({"at": "t", "counters": {"deadlocks": 1}}), encoding="utf-8")
    assert counters.load(p)[0] == {"deadlocks": 1}
    vals, _, why = counters.load(p, counters.SCOPE_INSTANCE)
    assert vals == {} and counters.is_scope_change(why)
