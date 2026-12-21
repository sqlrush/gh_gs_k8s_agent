"""参数差异缩到相邻两次快照(common/triage/guc_narrow.py,v1.7.3 rc10)。

机制(通用):WDR 每次快照都存一份全量参数;对「起点 → 中间那次」的差异二分,缩到相邻两次快照,k 不是起点时再比一次
k → k+1 核对。只用现成的 change.config_diff,查询总数与总时长有上限,到上限或没取到就保留原区间并注明。
名字与读数都是合成的:快照每小时一次,参数从某次快照起换成新值。
"""
import datetime as dt

from common.skillrecord import changes as change_record
from common.timewin import Point
from common.triage import guc_narrow

FIRST, COUNT = 100, 25
START = dt.datetime(2026, 3, 1, 0, 5, 0)


def _points(first=FIRST, count=COUNT):
    return [Point("snapshot", START + dt.timedelta(hours=i), first + i) for i in range(count)]


class _Runner:
    """按快照号给参数值:history = {参数名: ((从哪次快照起, 值), ...)}。missing 里的快照没存参数(差异为空)。"""

    def __init__(self, history, missing=(), fail=()):
        self.history, self.missing, self.fail, self.calls = history, set(missing), set(fail), []

    def _value(self, name, snap):
        return [val for since, val in self.history[name] if since <= snap][-1]

    def run(self, script, values):
        assert script == guc_narrow.SCRIPT
        begin, end = values["begin_snap"], values["end_snap"]
        self.calls.append((begin, end))
        if (begin, end) in self.fail:
            raise TimeoutError("timed out")
        if begin in self.missing or end in self.missing:
            return []
        return [{"param_name": n, "old_val": self._value(n, begin), "new_val": self._value(n, end), "unit": "",
                 "context": "user"} for n in sorted(self.history) if self._value(n, begin) != self._value(n, end)]


def _diffs(runner, begin=FIRST, end=FIRST + COUNT - 1):
    rows = runner.run(guc_narrow.SCRIPT, {"begin_snap": begin, "end_snap": end})
    runner.calls.clear()
    return rows


def test_a_change_is_narrowed_to_the_two_adjacent_snapshots_with_their_times():
    runner = _Runner({"track_mode": ((FIRST, "top"), (111, "all"))})
    rows = _diffs(runner)
    got = guc_narrow.narrow(runner, _points(), FIRST, 124, rows)
    snaps = got[0]["snapshots"]
    assert (snaps["begin_snap"], snaps["end_snap"]) == (110, 111)
    assert (snaps["begin_at"], snaps["end_at"]) == ("2026-03-01 10:05:00", "2026-03-01 11:05:00")
    assert snaps["narrowed_from"] == "WDR 快照 100 → 124"
    assert len(runner.calls) <= 6 and all(begin == FIRST for begin, _ in runner.calls[:-1])
    assert runner.calls[-1] == (110, 111), "k 不是起点时再比一次 k → k+1"
    assert "snapshots" not in rows[0], "不改入参"
    assert got[0]["new_val"] == "all" and got[0]["old_val"] == "top"


def test_params_changed_at_the_same_point_share_every_query():
    one = _Runner({"a_mode": ((FIRST, "x"), (107, "y"))})
    guc_narrow.narrow(one, _points(), FIRST, 124, _diffs(one))
    two = _Runner({"a_mode": ((FIRST, "x"), (107, "y")), "b_size": ((FIRST, "8"), (107, "16"))})
    got = guc_narrow.narrow(two, _points(), FIRST, 124, _diffs(two))
    assert len(two.calls) == len(one.calls)
    assert {(r["snapshots"]["begin_snap"], r["snapshots"]["end_snap"]) for r in got} == {(106, 107)}


def test_a_change_right_after_the_first_snapshot_needs_no_extra_check():
    runner = _Runner({"track_mode": ((FIRST, "top"), (101, "all"))})
    got = guc_narrow.narrow(runner, _points(), FIRST, 124, _diffs(runner))
    assert (got[0]["snapshots"]["begin_snap"], got[0]["snapshots"]["end_snap"]) == (100, 101)
    assert all(begin == FIRST for begin, _ in runner.calls)


def test_the_query_limit_keeps_the_wide_interval_and_names_the_part_left_to_compare():
    runner = _Runner({"track_mode": ((FIRST, "top"), (111, "all"))})
    got = guc_narrow.narrow(runner, _points(), FIRST, 124, _diffs(runner), max_queries=2)
    snaps = got[0]["snapshots"]
    assert (snaps["begin_snap"], snaps["end_snap"]) == (100, 124) and len(runner.calls) == 2
    assert snaps["not_narrowed"] == guc_narrow.NOTE_LIMIT and snaps["left"] == "WDR 快照 106 → 112"
    note = change_record.narrow_note(snaps)
    assert change_record.LEFT_RE.search(note).groups() == ("106", "112")


def test_the_time_limit_stops_before_the_next_query():
    ticks = iter([0.0, 0.0, 99.0, 99.0, 99.0])
    runner = _Runner({"track_mode": ((FIRST, "top"), (111, "all"))})
    got = guc_narrow.narrow(runner, _points(), FIRST, 124, _diffs(runner), clock=lambda: next(ticks))
    assert len(runner.calls) == 1 and got[0]["snapshots"]["not_narrowed"] == guc_narrow.NOTE_LIMIT


def test_a_snapshot_without_settings_is_not_taken_as_the_old_value():
    runner = _Runner({"track_mode": ((FIRST, "top"), (104, "all"))}, missing={103})
    got = guc_narrow.narrow(runner, _points(), FIRST, 124, _diffs(runner))
    snaps = got[0]["snapshots"]
    assert snaps["not_narrowed"] == guc_narrow.NOTE_FAILED and "left" not in snaps
    assert (snaps["begin_snap"], snaps["end_snap"]) == (100, 124)


def test_a_failed_query_keeps_the_wide_interval():
    runner = _Runner({"track_mode": ((FIRST, "top"), (111, "all"))}, fail={(FIRST, 112)})
    got = guc_narrow.narrow(runner, _points(), FIRST, 124, _diffs(runner))
    assert got[0]["snapshots"]["not_narrowed"] == guc_narrow.NOTE_FAILED
    assert "没缩到相邻两次快照" in change_record.narrow_note(got[0]["snapshots"])


def test_adjacent_or_unknown_snapshots_are_returned_as_they_are():
    runner = _Runner({"track_mode": ((FIRST, "top"), (111, "all"))})
    rows = _diffs(runner, 110, 111)
    assert guc_narrow.narrow(runner, _points(), 110, 111, rows) == tuple(rows) and not runner.calls
    assert guc_narrow.narrow(runner, _points(), 90, 124, rows) == tuple(rows) and not runner.calls
    assert guc_narrow.narrow(runner, _points(), FIRST, 124, []) == ()


def test_report_lines_name_the_parameter_the_snapshots_and_where_it_was_narrowed_from():
    runner = _Runner({"track_mode": ((FIRST, "top"), (111, "all"))})
    got = guc_narrow.narrow(runner, _points(), FIRST, 124, _diffs(runner))
    assert guc_narrow.lines(got) == ["- 参数 track_mode 在 WDR 快照 110 → 111（2026-03-01 10:05:00 → 2026-03-01 11:05:00）"
                                     "之间改的（由 WDR 快照 100 → 124 逐段比对缩小）。"]
    assert guc_narrow.lines([{"param_name": "x", "new_val": "1"}]) == []
