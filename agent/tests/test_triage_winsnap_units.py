"""首诊只给时间段时换成包住它的快照对,走现有的 WDR 任务(P2 第 1 条,v1.6.1 回放评测 MEM-4)。

原先 diagnose.py triage 只给 --begin-time/--end-time 时不换算快照对,instance_time、等待事件、负载序列、语句对比都不跑,
时间模型的数据库总耗时必是空,首诊必判「未取得覆盖所问故障时段的快照或语句记录」。现在用 timewin.cover 选包住所问时段的
最小快照对和紧挨在前的基线对交给原有 WDR 任务;快照对比所问时段宽很多时不拿摊薄的速率判「负载正常」;
实际评估的是哪一段、宽了多少,作为一条带编号的实测证据进台账。分钟级走势由 winprobe 的活跃会话补(另见其单测)。
"""
import datetime as dt
from dataclasses import replace

import pytest

from common import access, windata
from common.evidence.ledger import from_triage_pack
from common.triage import pack, time_model, winprobe, winsnap

SNAPS = {20615: "2026-12-08 11:00:02", 20616: "2026-12-08 12:00:02", 20617: "2026-12-08 13:00:02"}
NOW = "2026-12-08 13:20:00"
MEM_QUERY = "主库大约 1 小时 17 分钟前报了一批 memory is temporarily unavailable，一分钟左右后自己好了，当时是什么原因？"


def _snap_rows(ids=SNAPS):
    return [{"snapshot_id": str(k), "start_ts": v, "end_ts": v} for k, v in sorted(ids.items(), reverse=True)]


def _asp(minute, app, rows, points=6):
    return {"minute_ts": "2026-12-08 %s:00" % minute, "app_name": app, "sample_rows": str(rows),
            "sample_points": str(points), "avg_active": "%.2f" % (rows / points)}


# 12:03 那一分钟 trade-svc 冲到平均 150 个活跃会话,之后回落;之前同长的一段每分钟合计 15 个
STORM = [_asp("12:03", "trade-svc", 900), _asp("12:03", "order-svc", 60),
         *[r for m in ("12:04", "12:05", "12:06", "12:07", "12:08", "12:09", "12:10", "12:11", "12:12")
           for r in (_asp(m, "trade-svc", 36), _asp(m, "order-svc", 60))]]
BEFORE = [r for m in ("11:53", "11:54", "11:55", "11:56", "11:57", "11:58", "11:59", "12:00", "12:01", "12:02")
          for r in (_asp(m, "trade-svc", 30), _asp(m, "order-svc", 60))]


class Runner:
    """回放 WDR 快照目录、库时钟与快照区间的 WDR 查询;其余脚本返回空。"""

    def __init__(self, *, snaps=None, now=NOW, clock_error=False, postmaster="2026-11-23 03:10:22", asp=(), before=()):
        self.snaps = _snap_rows() if snaps is None else snaps
        self.now, self.clock_error, self.postmaster = now, clock_error, postmaster
        self.asp, self.before = asp, before
        self.calls = []

    def run(self, name, values=None):
        values = dict(values or {})
        self.calls.append((name, values))
        if name == "health.live_counters":
            if self.clock_error:
                raise access.QueryError("脚本 health.live_counters 不存在")
            return [{"item": "now", "value": self.now}, {"item": "postmaster_start", "value": self.postmaster},
                    {"item": "stats_reset", "value": ""}]
        if name == "wdr.snapshots":
            return list(self.snaps)[: int(values.get("limit", 500))]
        if name == "diag.asp_app_series":   # 所问时段从 12:03 起;更早的起点是之前同长的一段
            return list(self.asp if values["begin_time"] >= "2026-12-08 12:03" else self.before)
        if name == "waitevent.instance_time":
            return [{"stat_name": "DB_TIME", "delta_us": "7200000000"}, {"stat_name": "CPU_TIME", "delta_us": "3000000000"}]
        return []

    def names(self):
        return [name for name, _ in self.calls]

    def params(self, name):
        return [values for n, values in self.calls if n == name]


# ---------------------------------------------------------------- 选快照对

def test_hourly_snapshots_around_a_ten_minute_window_give_the_enclosing_pair_and_the_pair_before():
    plan = winsnap.resolve(Runner(), "2026-12-08 12:03:00", "2026-12-08 12:13:00")
    assert (plan.begin_snap, plan.end_snap) == (20616, 20617)
    assert (plan.base_begin_snap, plan.base_end_snap) == (20615, 20616)
    assert plan.span_s == 3600
    # 60 分钟的快照对套 10 分钟的窗口:按快照对算的速率会被摊薄,不拿去判「负载正常」;要补分钟级
    assert plan.coarse and plan.window_seconds == 0.0
    assert "快照 20616" in plan.note and "快照 20617" in plan.note and "宽 50 分钟" in plan.note
    assert "快照 20615" in plan.note, "说明里交代语句对比的基线取哪一对"


def test_a_window_close_to_the_snapshot_interval_keeps_its_rate():
    plan = winsnap.resolve(Runner(), "2026-12-08 12:05", "2026-12-08 12:55")
    assert (plan.begin_snap, plan.end_snap) == (20616, 20617)
    assert not plan.coarse and plan.window_seconds == 3600


def test_a_window_after_the_latest_snapshot_has_no_pair_and_says_why():
    plan = winsnap.resolve(Runner(), "2026-12-08 13:08", "2026-12-08 13:18")
    assert not plan.has_pair and plan.coarse and plan.window_seconds == 0.0
    assert "快照 20617" in plan.note and "活跃会话" in plan.note


def test_no_snapshots_at_all_has_no_pair():
    plan = winsnap.resolve(Runner(snaps=[]), "2026-12-08 12:03", "2026-12-08 12:13")
    assert not plan.has_pair and "没有任何快照" in plan.note


def test_the_baseline_pair_never_crosses_a_restart():
    plan = winsnap.resolve(Runner(postmaster="2026-12-08 11:30:00"), "2026-12-08 12:03", "2026-12-08 12:13")
    assert (plan.begin_snap, plan.end_snap) == (20616, 20617)
    assert plan.base_begin_snap is None and plan.base_end_snap is None


def test_unknown_db_clock_falls_back_to_the_snapshot_catalog():
    plan = winsnap.resolve(Runner(clock_error=True), "2026-12-08 12:03", "2026-12-08 12:13")
    assert (plan.begin_snap, plan.end_snap) == (20616, 20617)


@pytest.mark.parametrize("begin, end", [("", "2026-12-08 12:13"), ("昨天中午", "2026-12-08 12:13"),
                                        ("2026-12-08 12:13", "2026-12-08 12:03")])
def test_unusable_times_plan_nothing(begin, end):
    assert winsnap.resolve(Runner(), begin, end) is None


def test_a_failing_lookup_never_breaks_triage():
    class Broken(Runner):
        def run(self, name, values=None):
            raise RuntimeError("中间件断了")
    assert not winsnap.resolve(Broken(), "2026-12-08 12:03", "2026-12-08 12:13").has_pair


def test_coverage_fact_says_which_span_was_evaluated():
    plan = winsnap.resolve(Runner(), "2026-12-08 12:03:00", "2026-12-08 12:13:00")
    (fact,) = winsnap.facts(plan)
    assert fact.source == winsnap.SOURCE and fact.metric == winsnap.METRIC
    assert fact.value == 3600 and fact.baseline == 600 and fact.summary == plan.note
    assert fact.objects == ("快照 20616", "快照 20617")
    assert winsnap.facts(winsnap.resolve(Runner(), "2026-12-08 13:08", "2026-12-08 13:18")) == ()
    assert winsnap.facts(None) == ()


# ---------------------------------------------------------------- 首诊挂接

def _triage(tmp_path, runner, query=MEM_QUERY, **kw):
    return pack.collect_triage(runner, query_text=query, kb_dir=tmp_path / "missing", detail_dir=tmp_path, **kw)


def test_triage_given_only_times_runs_the_existing_wdr_tasks_on_the_enclosing_pair(tmp_path):
    runner = Runner()
    tri = _triage(tmp_path, runner, begin_time="2026-12-08 12:03:00", end_time="2026-12-08 12:13:00")
    # 故障段一次;有基线对时基线段再取一次(主瓶颈按相对基线的增量判,见 wait_event_delta)
    assert sorted(runner.params("waitevent.instance_time"), key=lambda p: p["b"]) == [
        {"b": 20615, "e": 20616}, {"b": 20616, "e": 20617}]
    assert {"b": 20616, "e": 20617, "top": 15} in runner.params("waitevent.events")
    assert {"begin_snap": 20616, "end_snap": 20617} in runner.params("env.wdr_load_series")
    assert runner.params("diag.sql_baseline_compare") == [
        {"cur_b": 20616, "cur_e": 20617, "base_b": 20615, "base_e": 20616, "limit": 15}]
    assert tri.time_model.db_time_ms == pytest.approx(7200000.0)
    assert tri.time_model.current_db_ms_per_s is None, "宽窗口的速率会被摊薄,不拿去判正常"
    assert tri.eval_window["begin"] == "2026-12-08 12:03:00", "所问时段照旧按用户说的写"
    assert "首诊未取得覆盖所问故障时段" not in tri.stop_decision.reason
    cover = [ev for ev in tri.evidence if ev.source == winsnap.SOURCE]
    assert len(cover) == 1 and cover[0].kind == "measured" and "宽 50 分钟" in cover[0].summary
    assert [ev.id for ev in tri.evidence] == ["E%d" % i for i in range(1, len(tri.evidence) + 1)]
    assert any(it.source == winsnap.SOURCE for it in from_triage_pack(tri, query_text=MEM_QUERY).items)


def test_a_window_close_to_the_snapshot_interval_passes_the_pair_span_to_the_time_model(tmp_path):
    tri = _triage(tmp_path, Runner(), begin_time="2026-12-08 12:05:00", end_time="2026-12-08 12:55:00")
    assert tri.time_model.current_db_ms_per_s == pytest.approx(2000.0)


def test_no_pair_keeps_the_old_time_only_path(tmp_path):
    runner = Runner()
    tri = _triage(tmp_path, runner, begin_time="2026-12-08 13:08:00", end_time="2026-12-08 13:18:00")
    assert runner.params("waitevent.instance_time") == []
    assert "env.obs_coverage" in runner.names(), "没有快照对时照旧核对历史来源"
    # 没有快照对时不记这条:时段覆盖由原有的历史来源核对交代,也不能让「已取得时段实测」的判定误以为有数
    assert not any(ev.source == winsnap.SOURCE for ev in tri.evidence)


def test_explicit_snapshots_and_now_mode_do_not_probe(tmp_path):
    runner = Runner()
    _triage(tmp_path, runner, begin_snap=20616, end_snap=20617)
    assert all(v.get("limit") != windata.SNAPSHOT_LOOKBACK for n, v in runner.calls if n == "wdr.snapshots")
    runner = Runner()
    tri = _triage(tmp_path, runner, query="现在数据库很慢")
    assert "health.live_counters" not in runner.names()
    assert not any(ev.source == winsnap.SOURCE for ev in tri.evidence)


# ---------------------------------------------------------------- 只到分钟的时间补成带秒

@pytest.mark.parametrize("raw, want", [("2026-12-08 12:03", "2026-12-08 12:03:00"),
                                       ("2026-12-08T12:03", "2026-12-08 12:03:00"),
                                       ("2026-12-08 12:03:07", "2026-12-08 12:03:07"),
                                       ("", ""), ("昨天中午", "昨天中午")])
def test_minute_precision_times_get_seconds(raw, want):
    assert winsnap.full_time(raw) == want


def test_triage_passes_full_timestamps_to_scripts_that_require_seconds(tmp_path):
    runner = Runner()
    tri = _triage(tmp_path, runner, begin_time="2026-12-08 12:03", end_time="2026-12-08 12:13")
    (drift,) = runner.params("diag.sql_plan_drift")
    assert (drift["begin_time"], drift["end_time"]) == ("2026-12-08 12:03:00", "2026-12-08 12:13:00")
    assert tri.eval_window["begin"] == "2026-12-08 12:03:00"


# ---------------------------------------------------------------- 分钟级活跃会话补时间模型的拐点

def test_window_active_fact_carries_the_minute_series_before_and_inside_the_window():
    runner = Runner(asp=STORM, before=BEFORE)
    (fact,) = winprobe.active(runner, dt.datetime(2026, 12, 8, 12, 3), dt.datetime(2026, 12, 8, 12, 13))
    assert fact.minutes[0] == ("2026-12-08 11:53:00", 15.0)
    assert ("2026-12-08 12:03:00", 160.0) in fact.minutes
    assert [m for m, _ in fact.minutes] == sorted(m for m, _ in fact.minutes)
    assert "minutes" not in fact.fields(), "台账里的证据写法不变"


def test_minute_series_gives_the_time_model_an_onset_hourly_snapshots_cannot():
    model = time_model.analyze_time_model([{"stat_name": "DB_TIME", "delta_us": "1000"}])
    assert model.onset_shape == "unknown"
    (fact,) = winprobe.active(Runner(asp=STORM, before=BEFORE),
                              dt.datetime(2026, 12, 8, 12, 3), dt.datetime(2026, 12, 8, 12, 13))
    refined = winsnap.refine_onset(model, (fact,))
    assert refined.onset_shape == "sudden" and refined.onset_ts == "2026-12-08 12:03:00"
    assert refined.peak_to_baseline_ratio > 5 and refined.onset_source == winprobe.TASK_ACTIVE
    assert model.onset_source == "", "WDR 序列判出的拐点不带来源(默认即 WDR)"
    assert model.onset_shape == "unknown", "不改原对象"
    assert winsnap.refine_onset(model, ()) is model


def test_a_gradual_rise_is_dated_at_its_first_elevated_minute_not_the_last_quiet_one():
    """detect_onset_shape 的渐变拐点给的是爬升前最后一个低点;分钟桶按起点记时,第一分钟升高的那一桶才是开始。"""
    quiet = [("2026-12-08 11:%02d:00" % m, 15.0) for m in range(53, 60)]
    ramp = [("2026-12-08 12:00:00", 15.0), ("2026-12-08 12:01:00", 90.0), ("2026-12-08 12:02:00", 160.0),
            ("2026-12-08 12:03:00", 16.0), ("2026-12-08 12:04:00", 15.0)]
    fact = winprobe.Fact(winprobe.TASK_ACTIVE, "", winprobe.METRIC_ACTIVE_SURGE, minutes=tuple(quiet + ramp))
    refined = winsnap.refine_onset(time_model.analyze_time_model(), (fact,))
    assert refined.onset_shape == "gradual" and refined.onset_ts == "2026-12-08 12:01:00"


def test_an_onset_already_found_in_the_snapshot_series_is_kept():
    model = replace(time_model.analyze_time_model(), onset_shape="gradual", onset_ts="2026-12-08 11:00:02")
    (fact,) = winprobe.active(Runner(asp=STORM, before=BEFORE),
                              dt.datetime(2026, 12, 8, 12, 3), dt.datetime(2026, 12, 8, 12, 13))
    assert winsnap.refine_onset(model, (fact,)) is model


def test_triage_time_model_and_timeline_get_the_minute_level_onset_with_its_source(tmp_path):
    """分钟序列补出的拐点要标明出处:时间线事件指向那条活跃会话证据的编号,不挂在 E1、不冒充 WDR 判出的拐点。"""
    runner = Runner(asp=STORM, before=BEFORE)
    tri = _triage(tmp_path, runner, begin_time="2026-12-08 12:03:00", end_time="2026-12-08 12:13:00")
    assert tri.time_model.onset_shape == "sudden" and tri.time_model.onset_ts == "2026-12-08 12:03:00"
    assert tri.time_model.onset_source == winprobe.TASK_ACTIVE
    assert tri.time_model.to_dict()["onset_source"] == winprobe.TASK_ACTIVE
    (active,) = [ev for ev in tri.evidence if ev.source == winprobe.TASK_ACTIVE]
    (onset,) = [ev for ev in tri.timeline if ev.category == "symptom"]
    assert onset.source == winprobe.TASK_ACTIVE and onset.evidence_id == active.id != "E1"
    assert "按 ASP 每分钟活跃会话判出" in onset.summary and "分辨率一分钟" in onset.summary
    assert "sudden" in onset.summary


def test_a_snapshot_series_onset_points_at_the_time_model_evidence_not_a_fixed_number():
    from common.triage import assessment
    from common.triage.pack import TriageEvidence
    model = replace(time_model.analyze_time_model(), onset_shape="gradual", onset_ts="2026-12-08 11:00:02",
                    peak_to_baseline_ratio=3.0)
    obs = type("Obs", (), {"changes": None, "time_model": model,
                           "locks": type("L", (), {"root_sessions": ()})()})()
    evidence = (TriageEvidence("E1", "triage.lock_history_coverage", "environment", "…"),
                TriageEvidence("E2", "triage.time_model", "time_model", "…"))
    (onset,) = assessment.timeline_events(obs, evidence)
    assert onset.source == "triage.time_model" and onset.evidence_id == "E2"
    assert onset.summary.startswith("负载/等待拐点(gradual")
