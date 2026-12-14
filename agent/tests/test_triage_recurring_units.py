"""窗口对比里的「新增语句」先和前一天同时段核对:每天定时跑的语句不算新增(v1.7.0)。

窗口对比的基线是紧挨在前、快照个数相同的一段(winsnap._base_pair),不是同期。每天定时跑一次的作业(日报过程、
夜间导出……)落在所问窗口里跑了 1 次、基线窗口里 0 次,driver 就是 new_sql,首诊记成「新增业务语句贡献窗口内
耗时增量」候选,回执的判断模板默认拿它交 confirmed —— 现场每次碰上都是误报。钉住:
  1. winsnap 另选一对「前一天同时段」的快照(两端各取离当前两端减一天最近的快照,差得太远或中间跨过重启 / 统计
     重置就没有);
  2. 只拿业务前 3 条里判成 new_sql 的语句号,逐条用 sqltune.stat_trend 取这条语句各快照时刻的累计值(不大范围取全部
     语句),两端相减;前一天同时段也执行过的改记 driver=recurring(带前一天的调用次数与单次耗时),摘要写明
     「前一天同时段也执行了 N 次…不算新增」,不再出「新增业务语句」候选,也不作调度线索;
  3. 前一天同时段没跑过、缺任一端快照(新环境、保留期短)、核对失败时一律照旧(核对失败记进单项降级);
  4. 没有 new_sql 时不多调一次中间件。
"""
import datetime as dt
import types

import pytest

from common import timewin
from common.triage import dispatch, pack, recurring, running_sql, sql_delta, winsnap

D0, D1 = "2026-12-12", "2026-12-11"
NOW = D0 + " 16:05:00"
JOB, HOT = "1945203376", "3058812746"


def _points(days=(D1, D0), hours=range(0, 17), jitter_s=2):
    return [timewin.Point("snapshot", dt.datetime.fromisoformat("%s %02d:00:%02d" % (d, h, jitter_s)),
                          (900 if d == D1 else 1000) + h) for d in days for h in hours]


def _pt(points, day, hour):
    return next(p for p in points if p.at.strftime("%Y-%m-%d %H") == "%s %02d" % (day, hour))


# ---------------------------------------------------------------- 选前一天同时段的快照对

def test_the_prior_pair_is_the_same_clock_period_one_day_earlier():
    pts = _points()
    pair = recurring.prior_pair(pts, _pt(pts, D0, 12), _pt(pts, D0, 16), None)
    assert [p.ref for p in pair] == [912, 916]


def test_snapshot_jitter_within_the_slack_still_matches():
    pts = [p if p.at.date().isoformat() == D0 else p._replace(at=p.at + dt.timedelta(minutes=7)) for p in _points()]
    pair = recurring.prior_pair(pts, _pt(pts, D0, 12), _pt(pts, D0, 16), None)
    assert [p.ref for p in pair] == [912, 916]


def test_no_prior_pair_without_snapshots_one_day_earlier():
    pts = _points(days=(D0,))
    assert recurring.prior_pair(pts, _pt(pts, D0, 12), _pt(pts, D0, 16), None) is None


def test_a_far_off_snapshot_is_not_the_same_period():
    pts = [p for p in _points() if not (p.at.date().isoformat() == D1 and p.at.hour in (11, 12, 13))]
    assert recurring.prior_pair(pts, _pt(pts, D0, 12), _pt(pts, D0, 16), None) is None


def test_the_prior_pair_never_crosses_a_restart():
    pts = _points()
    reset = dt.datetime.fromisoformat(D1 + " 14:30:00")
    assert recurring.prior_pair(pts, _pt(pts, D0, 12), _pt(pts, D0, 16), reset) is None
    early = dt.datetime.fromisoformat(D1 + " 08:30:00")             # 重启在前一天那段之前:那段本身连续,能用
    assert [p.ref for p in recurring.prior_pair(pts, _pt(pts, D0, 12), _pt(pts, D0, 16), early)] == [912, 916]


# ---------------------------------------------------------------- 标记

def _item(sql_id, driver="new_sql", cur_calls=1, cur_ms=455900.0, base_calls=0):
    return sql_delta.SqlDeltaItem(
        sql_id=sql_id, query_sample="CALL rpt.p_daily_report()", user_name="rpt_user", cur_calls=cur_calls,
        base_calls=base_calls, cur_db_ms=cur_ms, base_db_ms=0.0, delta_db_ms=cur_ms, cur_avg_ms=cur_ms / cur_calls,
        base_avg_ms=None, calls_ratio=None, avg_time_ratio=None, driver=driver, delta_share_pct=9.0,
        is_new_sql=driver == "new_sql")


def _trend(calls_at_912, calls_at_916, ms_per_call=468000.0, ids=range(900, 1017)):
    """stat_trend 的行:各快照时刻这条语句的累计次数与耗时(微秒)。912 / 916 之外的快照照 912 的值填。"""
    def row(sid):
        calls = calls_at_916 if sid >= 916 else calls_at_912
        return {"snapshot_id": str(sid), "snap_ts": "", "calls": str(calls), "total_us": str(calls * ms_per_call * 1000)}
    return [row(i) for i in ids]


JOB_RAN = _trend(30, 31)                   # 前一天那段跑了 1 次
JOB_IDLE = _trend(30, 30)                  # 前一天那段一次没跑


def test_prior_run_subtracts_the_two_prior_snapshots():
    assert recurring.prior_run(JOB_RAN, (912, 916)) == (1, 468000.0)
    assert recurring.prior_run(JOB_IDLE, (912, 916)) is None
    assert recurring.prior_run([r for r in JOB_RAN if r["snapshot_id"] != "912"], (912, 916)) is None   # 缺一端
    assert recurring.prior_run(_trend(31, 30), (912, 916)) is None                                        # 计数倒退


def test_a_new_statement_that_also_ran_one_day_earlier_is_recurring():
    marked = recurring.mark((_item(JOB), _item(HOT, driver="per_call_slower", base_calls=50000)),
                            {JOB: (1, 468000.0), HOT: (9, 1.0)})
    job, hot = marked
    assert job.driver == recurring.RECURRING and (job.prior_calls, job.prior_avg_ms) == (1, 468000.0)
    assert hot.driver == "per_call_slower" and hot.prior_calls is None
    assert "前一天同时段也执行了 1 次（单次 468000.0 ms）" in recurring.note(job) and "不算新增" in recurring.note(job)
    assert recurring.note(hot) == ""


@pytest.mark.parametrize("runs", [{}, {"42": (3, 10.0)}])
def test_without_a_run_one_day_earlier_it_stays_new(runs):
    (job,) = recurring.mark((_item(JOB),), runs)
    assert job.driver == "new_sql" and job.prior_calls is None


def test_a_recurring_statement_is_not_a_dispatch_lead():
    (job,) = recurring.mark((_item(JOB),), {JOB: (1, 468000.0)})
    assert dispatch.sql_needs_check(_item(JOB)) and not dispatch.sql_needs_check(job)


def test_to_dict_only_grows_when_checked():
    plain = _item(JOB)
    assert "prior_calls" not in plain.to_dict()
    (job,) = recurring.mark((plain,), {JOB: (1, 468000.0)})
    assert job.to_dict()["prior_calls"] == 1


# ---------------------------------------------------------------- 首诊里核对

class _Runner:
    def __init__(self, trends=None, fail=False):
        self.trends, self.fail, self.calls = dict(trends or {}), fail, []

    def run(self, name, values=None):
        self.calls.append((name, dict(values or {})))
        if self.fail:
            from common import access
            raise access.QueryError("中间件超时")
        return list(self.trends.get(str((values or {}).get("sid")), ())) if name == recurring.SCRIPT else []


def test_observe_asks_only_for_the_new_statements_by_id():
    other = _item("-77", cur_ms=300000.0)                                # 语句号可能为负
    hot = _item(HOT, driver="per_call_slower", base_calls=50000)
    runner = _Runner({JOB: JOB_RAN, "-77": JOB_IDLE})
    sqls, notes = recurring.observe(runner, (hot, _item(JOB), other), (912, 916), deadline=float("inf"))
    assert runner.calls == [(recurring.SCRIPT, {"sid": int(JOB), "days": recurring.DAYS}),
                            (recurring.SCRIPT, {"sid": -77, "days": recurring.DAYS})]
    assert [s.driver for s in sqls] == ["per_call_slower", recurring.RECURRING, "new_sql"] and notes == []


def test_observe_skips_when_nothing_is_new_or_there_is_no_prior_pair():
    runner = _Runner()
    hot = _item(HOT, driver="per_call_slower", base_calls=50000)
    assert recurring.observe(runner, (hot,), (912, 916), deadline=float("inf")) == ((hot,), [])
    assert recurring.observe(runner, (_item(JOB),), None, deadline=float("inf")) == ((_item(JOB),), [])
    assert runner.calls == []


def test_a_failed_check_keeps_the_items_and_records_why():
    sqls, notes = recurring.observe(_Runner(fail=True), (_item(JOB),), (912, 916), deadline=float("inf"))
    assert sqls[0].driver == "new_sql" and notes and recurring.SCRIPT in notes[0]


def test_no_time_left_skips_the_check_quietly():
    runner = _Runner({JOB: JOB_RAN})
    sqls, notes = recurring.observe(runner, (_item(JOB),), (912, 916), deadline=0.0)
    assert sqls[0].driver == "new_sql" and runner.calls == [] and notes and "同期核对" in notes[0]


# ---------------------------------------------------------------- winsnap 带出前一天同时段那对

class _SnapRunner:
    def __init__(self, days=(D1, D0)):
        self.rows = [{"snapshot_id": str(p.ref), "start_ts": p.at.strftime("%Y-%m-%d %H:%M:%S"),
                      "end_ts": p.at.strftime("%Y-%m-%d %H:%M:%S")} for p in reversed(_points(days=days))]

    def run(self, name, values=None):
        if name == "health.live_counters":
            return [{"item": "now", "value": NOW}, {"item": "postmaster_start", "value": "2026-11-23 03:10:22"},
                    {"item": "stats_reset", "value": ""}]
        if name == "wdr.snapshots":
            return list(self.rows)
        return []


def test_winsnap_plans_the_prior_pair_next_to_the_adjacent_base():
    plan = winsnap.resolve(_SnapRunner(), D0 + " 12:00:00", D0 + " 16:00:00")
    assert (plan.begin_snap, plan.end_snap, plan.base_begin_snap, plan.base_end_snap) == (1012, 1016, 1008, 1012)
    assert plan.prior == (912, 916)
    assert winsnap.resolve(_SnapRunner(days=(D0,)), D0 + " 12:00:00", D0 + " 16:00:00").prior is None


# ---------------------------------------------------------------- 端到端:不再出「新增业务语句」候选

NEW_TITLE = "新增业务语句贡献窗口内耗时增量"
CUR_ROWS = [
    {"sql_id": JOB, "user_name": "rpt_user", "cur_calls": "1", "base_calls": "0", "cur_db_ms": "455900",
     "base_db_ms": "0", "delta_db_ms": "455900", "cur_avg_ms": "455900", "base_avg_ms": "", "cur_cpu_ms": "1",
     "cur_io_ms": "1", "is_new_sql": "1", "query_sample": "CALL rpt.p_daily_report()"},
]


class _PipeRunner(_SnapRunner):
    def __init__(self, trend):
        super().__init__()
        self.trend, self.calls = trend, []

    def run(self, name, values=None):
        self.calls.append(name)
        if name == "diag.sql_baseline_compare":
            return list(CUR_ROWS)
        if name == recurring.SCRIPT:
            return list(self.trend) if str((values or {}).get("sid")) == JOB else []
        return super().run(name, values)


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(running_sql, "SAMPLE_INTERVAL_S", 0.0)


def _triage(tmp_path, trend):
    return pack.collect_triage(_PipeRunner(trend), query_text="", begin_time=D0 + " 12:00:00",
                               end_time=D0 + " 16:00:00", env_profile=types.SimpleNamespace(param_layer={}),
                               kb_dir=tmp_path / "missing", detail_dir=tmp_path)


def test_a_daily_job_is_no_longer_a_new_statement_candidate(tmp_path):
    result = _triage(tmp_path, JOB_RAN)
    assert NEW_TITLE not in [c["title"] for c in result.candidate_causes]
    item = next(ev for ev in result.evidence if ev.source == "triage.sql_delta" and JOB in ev.objects)
    assert item.metric != "sql_new_load" and "前一天同时段也执行了 1 次" in item.summary


def test_a_statement_that_did_not_run_one_day_earlier_keeps_the_old_candidate(tmp_path):
    result = _triage(tmp_path, JOB_IDLE)
    assert NEW_TITLE in [c["title"] for c in result.candidate_causes]


def test_without_snapshots_one_day_earlier_nothing_is_called_recurring(tmp_path):
    """新环境 / 快照保留期短:没有前一天那对快照就不核对,照原口径判新增,不会把语句都当成定时的。"""
    runner = _PipeRunner(JOB_RAN)
    runner.rows = [r for r in runner.rows if r["start_ts"].startswith(D0)]
    result = pack.collect_triage(runner, query_text="", begin_time=D0 + " 12:00:00", end_time=D0 + " 16:00:00",
                                 env_profile=types.SimpleNamespace(param_layer={}), kb_dir=tmp_path / "missing",
                                 detail_dir=tmp_path)
    assert NEW_TITLE in [c["title"] for c in result.candidate_causes]
    assert recurring.SCRIPT not in runner.calls
