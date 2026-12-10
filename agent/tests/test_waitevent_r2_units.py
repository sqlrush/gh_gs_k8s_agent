"""gaussdb-waitevent 1.6.1 r2:解析 / 计划占比、--begin/--end 逐窗口、昨天同一时段基线、STATUS 类说明。

全部用假 runner,不连库;快照号、时刻、耗时都是虚构的中性数值。
"""
import datetime as dt
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-waitevent" / "scripts"))
# 别的技能有同名模块(baseline / render 等);整套一起跑时先清掉,保证导入的是 waitevent 自己的
for _m in ("baseline", "render", "waitevent", "dbtime", "eventstats", "parseplan", "rangesum", "readio", "snaplist"):
    sys.modules.pop(_m, None)

import baseline  # noqa: E402
import dbtime  # noqa: E402
import parseplan  # noqa: E402
import rangesum  # noqa: E402
import snaplist  # noqa: E402
import waitevent  # noqa: E402

_T0 = dt.datetime(2026, 1, 1, 0, 0, 3)
_FIRST = 100


def _time_rows(db_s, parse_s=0.0, plan_s=0.0, rewrite_s=0.0, cpu_ratio=0.4):
    vals = {"DB_TIME": db_s, "EXECUTION_TIME": db_s * 0.6, "CPU_TIME": db_s * cpu_ratio,
            "DATA_IO_TIME": db_s * 0.1, "NET_SEND_TIME": 0.0, "PARSE_TIME": parse_s, "PLAN_TIME": plan_s,
            "REWRITE_TIME": rewrite_s, "PL_EXECUTION_TIME": 0.0, "PL_COMPILATION_TIME": 0.0}
    return [{"stat_name": k, "delta_us": str(int(v * 1e6))} for k, v in vals.items()]


def _bd(db_s, parse_s=0.0, plan_s=0.0, rewrite_s=0.0):
    return dbtime.breakdown(_time_rows(db_s, parse_s, plan_s, rewrite_s))


class _Runner:
    """每小时一个快照(整点后 3 秒),编号从 _FIRST 起连续。time_for(e) 给出以 e 结尾的窗口的时间模型。"""

    def __init__(self, count=60, time_for=None, timed=True, missing=()):
        self.ids = [i for i in range(_FIRST, _FIRST + count) if i not in set(missing)]
        self.time_for = time_for or (lambda b, e: _time_rows(1000.0))
        self.timed = timed
        self.calls = []

    def _at(self, i):
        return _T0 + dt.timedelta(hours=i - _FIRST)

    def run(self, script, values=None):
        v = dict(values or {})
        self.calls.append((script, v))
        if script == "wdr.snapshots":
            rows = [{"snapshot_id": str(i), "start_ts": self._at(i).strftime("%Y-%m-%d %H:%M:%S") if self.timed else ""}
                    for i in sorted(self.ids, reverse=True)]
            return rows[: int(v["limit"])]
        if script == "wdr.window":
            return [{"b_start": self._at(v["begin"]).strftime("%Y-%m-%d %H:%M"),
                     "e_start": self._at(v["end"]).strftime("%Y-%m-%d %H:%M"),
                     "dur": str(int((v["end"] - v["begin"]) * 60))}]
        if script == "waitevent.instance_time":
            return self.time_for(v["b"], v["e"])
        if script == "waitevent.events":
            return []
        raise AssertionError("没料到的脚本 %s" % script)

    def pairs(self, script="waitevent.instance_time"):
        return [(c[1]["b"], c[1]["e"]) for c in self.calls if c[0] == script]


# ---------------------------------------------------------------- 第 54 条:解析 / 计划占比

def test_parse_plan_share_over_the_threshold_is_a_finding():
    found = parseplan.judge(_bd(1000.0, parse_s=50.0, plan_s=70.0))
    assert [f.code for f in found] == [parseplan.CODE]
    assert "12.0%" in found[0].value


def test_parse_plan_share_below_threshold_without_a_jump_is_quiet():
    assert parseplan.judge(_bd(1000.0, parse_s=20.0, plan_s=30.0), _bd(1000.0, parse_s=20.0, plan_s=25.0)) == []


def test_a_jump_from_the_previous_window_is_reported_even_below_the_absolute_threshold():
    cur, prev = _bd(1000.0, parse_s=30.0, plan_s=40.0), _bd(1000.0, parse_s=4.0, plan_s=6.0)
    found = parseplan.judge(cur, prev)
    assert [f.code for f in found] == [parseplan.CODE]
    assert "涨到约 7 倍" in found[0].evidence and "前一窗口 1.0%" in found[0].evidence


def test_a_jump_on_a_tiny_share_is_not_reported():
    assert parseplan.judge(_bd(1000.0, parse_s=2.0, plan_s=2.0), _bd(1000.0, parse_s=0.1, plan_s=0.1)) == []


def test_previous_window_at_zero_counts_as_a_jump():
    found = parseplan.judge(_bd(1000.0, parse_s=30.0, plan_s=30.0), _bd(1000.0))
    assert found and "前一窗口为 0" in found[0].evidence


def test_rewrite_time_is_part_of_the_stage_sum():
    found = parseplan.judge(_bd(1000.0, parse_s=40.0, plan_s=40.0, rewrite_s=30.0))
    assert found and "11.0%" in found[0].value and "REWRITE_TIME 3.0%" in found[0].evidence


def test_idle_and_restarted_windows_are_not_judged():
    assert parseplan.judge(_bd(1000.0, parse_s=300.0), idle=True) == []
    restarted = dbtime.breakdown([dict(r, delta_us="-" + r["delta_us"]) if r["stat_name"] == "DB_TIME" else r
                                  for r in _time_rows(1000.0, parse_s=300.0)])
    assert restarted.restarted and parseplan.judge(restarted) == []


def test_the_finding_names_the_usual_mechanisms_and_a_next_step_exists():
    found = parseplan.judge(_bd(1000.0, parse_s=80.0, plan_s=80.0))
    assert "绑定变量" in found[0].evidence and "计划缓存" in found[0].evidence
    assert parseplan.CODE in waitevent._NEXT and "--by calls" in waitevent._NEXT[parseplan.CODE]


def test_collect_compares_each_window_with_the_one_right_before_it():
    def time_for(b, e):
        return _time_rows(1000.0, parse_s=40.0, plan_s=30.0) if e == _FIRST + 59 else _time_rows(1000.0, 3.0, 4.0)
    rep = waitevent.collect(_Runner(time_for=time_for), snapshots=3)
    codes = [[f.code for f in w.findings] for w in rep.windows]
    assert codes == [[], [parseplan.CODE]]
    assert [f.code for f in rep.findings] == [parseplan.CODE]


# ---------------------------------------------------------------- 第 34 / 55 条:--begin/--end 逐窗口

def test_begin_end_across_several_snapshots_lists_each_window():
    r = _Runner()
    rep = waitevent.collect(r, begin=_FIRST + 10, end=_FIRST + 13)
    assert r.pairs() == [(110, 111), (111, 112), (112, 113)]
    assert len(rep.windows) == 3 and rep.plan.ranged and rep.plan.note == ""


def test_adjacent_begin_end_does_not_list_snapshots_when_not_comparing():
    r = _Runner()
    waitevent.collect(r, begin=_FIRST + 1, end=_FIRST + 2)
    assert not any(c[0] == "wdr.snapshots" for c in r.calls)
    assert r.pairs() == [(101, 102)]


def test_a_gap_in_the_snapshot_ids_is_skipped_not_invented():
    plan = snaplist.range_plan(snaplist.list_snapshots(_Runner(missing=(112,)), 200), 110, 114)
    assert plan.pairs == ((110, 111), (111, 113), (113, 114))


def test_ids_older_than_the_listed_snapshots_are_filled_consecutively():
    snaps = tuple(snaplist.Snap(i, None) for i in range(120, 130))
    assert snaplist.range_plan(snaps, 116, 121).pairs == ((116, 117), (117, 118), (118, 119), (119, 120), (120, 121))


def test_too_many_windows_keep_the_last_ones_and_say_where_it_was_cut():
    plan = snaplist.range_plan((), 100, 130, max_windows=24)
    assert len(plan.pairs) == 24 and plan.pairs[0] == (106, 107) and plan.pairs[-1] == (129, 130)
    assert "只列出最后 24 个" in plan.note and "`--begin 100 --end 106`" in plan.note


def test_begin_not_before_end_is_an_explicit_error():
    with pytest.raises(ValueError, match="--begin 要小于 --end"):
        snaplist.range_plan((), 120, 120)


def test_range_total_adds_the_windows_and_warns_it_dilutes_spikes():
    rep = waitevent.collect(_Runner(time_for=lambda b, e: _time_rows(1000.0, parse_s=10.0)), begin=110, end=112)
    text = waitevent.render_markdown(rep)
    assert "## 整段合计（快照 110 → 112，2 个窗口相加）" in text
    assert "DB_TIME = 2000000000 us" in text and "摊薄" in text


def test_range_total_refuses_to_add_across_a_restart():
    def time_for(b, e):
        rows = _time_rows(1000.0)
        return [dict(x, delta_us="-1") for x in rows] if e == 111 else rows
    rep = waitevent.collect(_Runner(time_for=time_for), begin=110, end=112)
    assert "整段不能相加" in rangesum.render_block(rep.windows, 110, 112)


def test_a_single_window_has_no_range_total():
    rep = waitevent.collect(_Runner(), begin=110, end=111)
    assert "整段合计" not in waitevent.render_markdown(rep)


# ---------------------------------------------------------------- 第 47 条:昨天同一时段

def test_the_latest_window_is_set_beside_the_same_hours_yesterday():
    def time_for(b, e):
        return _time_rows(1100.0) if e == _FIRST + 59 else _time_rows(1000.0)
    r = _Runner(time_for=time_for)
    rep = waitevent.collect(r, snapshots=3, compare_yesterday=True)
    assert rep.baseline.pair == (_FIRST + 34, _FIRST + 35)
    text = baseline.render_block(rep.baseline)
    assert "1.10 倍（多 10%）" in text and "快照 134 → 135" in text and "日内规律" in text


def test_yesterday_found_within_tolerance_when_snapshots_drift_a_few_minutes():
    snaps = (snaplist.Snap(1, dt.datetime(2026, 1, 1, 10, 4)), snaplist.Snap(2, dt.datetime(2026, 1, 1, 11, 6)),
             snaplist.Snap(3, dt.datetime(2026, 1, 2, 10, 0)), snaplist.Snap(4, dt.datetime(2026, 1, 2, 11, 0)))
    pair, why = baseline.find_pair(snaps, snaps[2].at, snaps[3].at)
    assert (pair[0].id, pair[1].id) == (1, 2) and why == ""


def test_no_snapshots_reaching_back_a_day_is_said_not_raised():
    r = _Runner(count=10)
    rep = waitevent.collect(r, snapshots=3, compare_yesterday=True)
    assert rep.baseline.bd is None and "回溯不到昨天同一时段" in rep.baseline.note
    assert "取不到昨天同一时段的数" in baseline.render_block(rep.baseline)


def test_snapshots_without_times_cannot_be_aligned():
    rep = waitevent.collect(_Runner(timed=False), snapshots=3, compare_yesterday=True)
    assert rep.baseline.bd is None and "起止时刻取不到" in rep.baseline.note


def test_yesterday_across_a_restart_is_not_compared():
    def time_for(b, e):
        return [dict(x, delta_us="-5") for x in _time_rows(1.0)] if e == _FIRST + 35 else _time_rows(1000.0)
    rep = waitevent.collect(_Runner(time_for=time_for), snapshots=3, compare_yesterday=True)
    assert rep.baseline.bd is None and "跨过一次实例重启" in rep.baseline.note


def test_windows_of_different_length_are_compared_per_minute():
    today = waitevent.Window(10, 11, "x", _bd(2000.0), [], 7200.0)
    bl = baseline.Baseline("x", today.breakdown, 7200.0, (1, 2), "y", _bd(1000.0), 3600.0)
    text = baseline.render_block(bl)
    assert "基本持平" in text and "按每分钟折算" in text


def test_json_output_does_not_fetch_yesterday(monkeypatch, capsys):
    r = _Runner()
    monkeypatch.setattr(waitevent.access, "for_conn", lambda *a, **k: r)
    assert waitevent.main(["-c", "x", "--format", "json"]) == 0
    assert all(c[1]["limit"] == waitevent.DEFAULT_SNAPSHOTS for c in r.calls if c[0] == "wdr.snapshots")
    assert len(r.pairs()) == waitevent.DEFAULT_SNAPSHOTS - 1


def test_markdown_output_includes_the_yesterday_block(monkeypatch, capsys):
    monkeypatch.setattr(waitevent.access, "for_conn", lambda *a, **k: _Runner())
    assert waitevent.main(["-c", "x"]) == 0
    assert "## 与昨天同一时段对比" in capsys.readouterr().out


# ---------------------------------------------------------------- 第 13 条:STATUS 类看不到

def test_report_says_status_class_hides_sync_replication_waits_and_where_to_look():
    text = waitevent.render_markdown(waitevent.collect(_Runner(), snapshots=2))
    assert "wait wal sync" in text and "gaussdb-health" in text and "复制维度" in text
