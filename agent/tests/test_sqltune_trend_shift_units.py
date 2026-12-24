"""SQL 优化「现状与趋势」:持续变慢的起点与起点后的下一步(r2)。

起因:「突然变慢」要求单小时 ≥ 100 ms,几 ms 抬到几十 ms 并一直维持的语句判不出来,报告还写「近 7 天没有突然变慢的小时」,
不给起点;模型拿不到「从某个时间点起变慢」这个锚点,不会去查起点前后新出现的负载。
钉住:连续 ≥ 3 个小时都 ≥ 起点前中位数 3 倍才算持续变慢(单小时尖峰、两小时、亚毫秒级都不算;每天同一时段的抬升不算);
报起点、倍数、是否回落;计划在起点前后没变或比不了时,给出起点前后两段窗口的对比命令;计划变化对得上起点时不给。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
for _m in ("render", "sqltrend", "sqltrendmd", "trendhint"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))
sys.path.insert(0, str(_ROOT))

import sqltrend as T  # noqa: E402
import sqltrendmd as TM  # noqa: E402
import trendhint as H  # noqa: E402

def _hour(i):
    day, hour = divmod(i, 24)
    return "2026-11-%02d %02d:00" % (1 + day, hour)


def _series(levels, calls=100):
    return [T.HourPoint(_hour(i), calls, calls * ms) for i, ms in enumerate(levels)]


def _step(before_ms, after_ms, before_n=30, after_n=10):
    return _series([before_ms] * before_n + [after_ms] * after_n)


def _hist(rows):
    return T.parse_history([{"hour": h, "runs": "3", "avg_ms": "1", "max_ms": "2", "plan_sig": sig,
                             "query_plan": plan} for h, sig, plan in rows])


_SEQ = "Seq Scan on t  (cost=0..900 rows=9 width=4)"
_IDX = "Index Scan using i on t  (cost=1..2 rows=1 width=4)"


def test_sustained_step_below_the_jump_floor_reports_its_onset():
    points = _step(6.0, 60.0)
    assert T.find_jump(points) is None                         # 单小时都不到 100 ms
    s = T.find_shift(points)
    assert s and s.hour == _hour(30) and s.last_hour == _hour(39) and s.hours == 10 and s.ongoing
    assert round(s.ratio, 1) == 10.0 and round(s.baseline_ms, 1) == 6.0
    out = TM.trend_section(T.TrendReport(points=points, shift=s))
    assert "**持续变慢**:变慢始于%s 这一小时,从这一段起连续 10 个有执行的小时平均 60.0 ms" % _hour(30) in out
    assert "是起点前 24 小时中位数 6.0 ms 的 10.0 倍,到最近一小时仍未回落" in out
    assert "没有突然变慢的小时" not in out and "持续变慢起点前后:" in out


def test_spikes_short_rises_and_tiny_values_are_not_a_shift():
    assert T.find_shift(_series([6.0] * 30 + [60.0] + [6.0] * 5)) is None           # 单小时尖峰
    assert T.find_shift(_series([6.0] * 30 + [60.0, 60.0] + [6.0] * 5)) is None     # 两小时
    assert T.find_shift(_step(1.0, 4.0)) is None                                    # 不到 SHIFT_MIN_MS
    assert T.find_shift(_step(6.0, 15.0)) is None                                   # 不到 3 倍
    assert T.find_shift(_series([6.0, 6.0, 60.0, 60.0, 60.0])) is None              # 基线不够 3 个点


def test_a_shift_that_came_back_down_says_so():
    points = _series([6.0] * 30 + [60.0] * 4 + [6.0] * 6)
    s = T.find_shift(points)
    assert s and s.hours == 4 and not s.ongoing
    assert ",%s 之后回落" % _hour(33) in TM._shift_line(T.TrendReport(points=points, shift=s))


def _diurnal(days, end_hour):
    """每天 08:00–17:00 白天平均 12 ms,其余 2 ms:每天都一样,不是变慢。"""
    levels = [12.0 if 8 <= (i % 24) <= 17 else 2.0 for i in range(days * 24 + end_hour + 1)]
    return _series(levels)


def test_the_same_rise_every_day_is_not_a_shift():
    assert T.find_shift(_diurnal(3, 23)) is None               # 窗口在夜里结束
    assert T.find_shift(_diurnal(3, 12)) is None               # 窗口在白天结束(最后一段「还没回落」)
    shifted = [ms * (10.0 if i >= 60 else 1.0) for i, ms in enumerate(p.avg_ms for p in _diurnal(3, 23))]
    s = T.find_shift(_series(shifted))                         # 真变慢了:比昨天同一小时也高出 3 倍以上
    assert s and s.hour == _hour(60)


def test_plan_unchanged_across_the_onset_points_to_the_load_around_it():
    points = _step(6.0, 60.0)
    hist = _hist([(_hour(10), "a", _IDX), (_hour(32), "a", "")])
    r = T.TrendReport(points=points, history=hist, changes=T.plan_changes(hist), shift=T.find_shift(points))
    assert not T.no_record_before_jump(r) and T.onset_hour(r) == _hour(30)
    plan = TM.plan_section(r)
    assert "持续变慢起点(始于%s 这一小时)前后都记下了执行,执行计划没有变" % _hour(30) in plan
    hint = H.next_step(r)
    assert "执行计划在起点前后没有变" in hint
    # 起点标 06:00(05:00–06:00 或 06:00–07:00 那一小时变慢):起点后一段 05:00 起两小时,起点前取同样长的一段
    assert "`topsql.py --from '2026-11-02 05:00' --to '2026-11-02 07:00'`" in hint
    assert "`topsql.py --from '2026-11-02 03:00' --to '2026-11-02 05:00'`" in hint
    assert "--by reads" not in hint                            # 时间段模式不支持按读块排(取数脚本里没有原始值)
    assert "wdr.py snaps --from '2026-11-02 03:00' --to '2026-11-02 07:00'" in hint
    assert hint in TM.trend_section(r)


def test_a_plan_change_at_the_onset_is_the_suspect_and_no_load_hint():
    points = _step(6.0, 60.0)
    hist = _hist([(_hour(10), "a", _IDX), (_hour(30), "b", _SEQ)])
    r = T.TrendReport(points=points, history=hist, changes=T.plan_changes(hist), shift=T.find_shift(points))
    assert "**持续变慢的时间(始于%s 这一小时)与执行计划变化(%s)吻合**" % (_hour(30), _hour(30)) in TM.plan_section(r)
    assert H.next_step(r) == "" and "下一步" not in TM.trend_section(r)


def test_no_record_before_a_shift_does_not_claim_the_plan_is_unchanged():
    points = _step(6.0, 60.0)
    hist = _hist([(_hour(31), "a", _IDX), (_hour(35), "a", "")])
    r = T.TrendReport(points=points, history=hist, changes=T.plan_changes(hist), shift=T.find_shift(points))
    assert T.no_record_before_jump(r)
    assert "持续变慢(始于%s 这一小时)之前没有记下的执行" % _hour(30) in TM.plan_section(r)
    hint = H.next_step(r)
    assert "起点之前没有记下的执行,比不出计划有没有变" in hint and "两头都要查" in hint
    assert "变慢多半来自这条语句之外" not in hint and "gaussdb-changes:索引增删、统计信息" in hint
    no_hist = T.TrendReport(points=points, shift=T.find_shift(points))
    assert "执行计划历史里没有这条语句的记录" in H.next_step(no_hist)


def test_no_onset_no_hint_and_old_wording_stays():
    steady = _series([20.0] * 40)
    r = T.TrendReport(points=steady, jump=T.find_jump(steady), shift=T.find_shift(steady))
    assert H.next_step(r) == ""
    out = TM.trend_section(r)
    assert "近 7 天没有突然变慢的小时" in out and "持续变慢" not in out and "下一步" not in out


def test_a_sustained_jump_over_the_floor_keeps_the_jump_line_and_adds_the_shift():
    points = _step(20.0, 200.0)
    r = T.TrendReport(points=points, jump=T.find_jump(points), shift=T.find_shift(points))
    out = TM.trend_section(r)
    assert "**突然变慢**:变慢始于%s 这一小时" % _hour(30) in out and "**持续变慢**:变慢始于%s 这一小时" % _hour(30) in out
    assert "突然变慢前后:" in out and "下一步" in out


class _Runner:
    def __init__(self, data):
        self.data = data

    def run(self, script, values):
        return self.data.get(script, [])


def _snaps(levels):
    rows, calls, total = [{"snapshot_id": "0", "snap_ts": "2026-11-01 00:00:05", "calls": "0", "total_us": "0"}], 0, 0.0
    for i, ms in enumerate(levels, 1):
        calls, total = calls + 100, total + 100 * ms
        rows.append({"snapshot_id": str(i), "snap_ts": _hour(i) + ":05",
                     "calls": str(calls), "total_us": str(int(total * 1000))})
    return rows


def test_collect_fills_the_shift_and_json_carries_its_ratio():
    r = T.collect(_Runner({T.TREND_SCRIPT: _snaps([6.0] * 30 + [60.0] * 10)}), "12345")
    assert r.jump is None and r.shift and r.shift.hours == 10
    assert TM.to_dict(r)["shift"]["ratio"] == 10.0


def _snaps_at(minute_second, levels):
    """快照打在每小时的 minute_second(如 "00:05" 整点后、"58:00" 整点前)。"""
    rows, calls, total = [], 0, 0.0
    for i, ms in enumerate([0.0] + list(levels)):
        if i:
            calls, total = calls + 100, total + 100 * ms
        rows.append({"snapshot_id": str(i), "snap_ts": _hour(i)[:-2] + minute_second,
                     "calls": str(calls), "total_us": str(int(total * 1000))})
    return rows


def test_each_point_knows_which_two_snapshots_it_spans_and_the_onset_is_written_as_that_span():
    after, _ = T.hourly(_snaps_at("00:05", [6.0] * 30 + [60.0] * 10))     # 整点后几秒:标 H 的点覆盖 H-1h~H
    assert (after[0].hour, after[0].since, after[0].until) == (_hour(1), _hour(0), _hour(1))
    r = T.TrendReport(points=after, shift=T.find_shift(after))
    assert r.shift.hour == _hour(31) and T.onset_floor(r) == _hour(30)
    out = TM.trend_section(r)
    assert "**持续变慢**:变慢始于快照 %s 到快照 %s 之间,从这一段起" % (_hour(30), _hour(31)) in out
    assert "那一小时起" not in out and "这一小时" not in out          # 不再取整到小时标(快照不在整点时会说晚)
    before, _ = T.hourly(_snaps_at("58:00", [6.0] * 30 + [60.0] * 10))    # 整点前几分钟:标 H 的点覆盖 (H-1):58~H:58
    r2 = T.TrendReport(points=before, shift=T.find_shift(before))
    assert r2.shift.hour == _hour(31) and T.onset_floor(r2) == _hour(30)    # 起始快照在上一小时,往早里取


def test_records_inside_the_onset_span_count_as_after_the_slowdown():
    """突然变慢标在 H(快照在整点后几秒,覆盖 H-1h~H),执行历史按执行时刻取整点记成 H-1h:那也是变慢之后的执行,
    不能当成「变慢前后都有记录、计划没变 → 原因在计划之外」。"""
    points, _ = T.hourly(_snaps_at("00:05", [20.0] * 30 + [400.0] * 3))
    jump = T.find_jump(points)
    assert jump and jump.hour == _hour(31)
    hist = _hist([(_hour(30), "a", _IDX), (_hour(31), "a", "")])
    r = T.TrendReport(points=points, jump=jump, history=hist, changes=T.plan_changes(hist))
    assert T.no_record_before_jump(r)
    out = TM.plan_section(r)
    assert "比不出计划有没有变" in out and "原因多半在计划之外" not in out and "没有变过" not in out
    assert "同一张表上其他语句的历史计划" in out


def _stats(cpu_ms, io_ms, calls=1000, total_ms=20000.0):
    return T.Stats(calls=calls, avg_ms=total_ms / calls, max_ms=1.0, min_ms=1.0, total_ms=total_ms,
                   cpu_ms=cpu_ms, io_ms=io_ms)


def test_io_dominated_sustained_slowdown_is_called_a_cache_victim_and_holds_back_indexes():
    points = _step(6.0, 60.0)
    shift = T.find_shift(points)
    # 累计 1000 次共 20 s,按变慢前每次 6 ms 算多出 14 s;数据 IO 12 s 够解释大半,每次 CPU 4 ms 没涨过 6 ms
    victim = T.TrendReport(points=points, shift=shift, stats=_stats(cpu_ms=4000.0, io_ms=12000.0))
    hint = H.next_step(victim)
    assert H.io_split(victim) and "**多出来的耗时主要是读盘**" in hint and "缓存被别的大扫描挤掉的受害者" in hint
    assert "**先别给这条语句加索引或改写**" in hint and "wdr.py collect --focus top-sql" in hint
    assert "计划这边若查不出变化" in hint                           # 没有执行历史:受害者是有条件的推断
    assert "按变慢前每次 6.0 ms 算多出约 14 秒,累计数据 IO 12 秒" in hint and "每次平均 CPU 4.0 ms" in hint
    cpu_bound = T.TrendReport(points=points, shift=shift, stats=_stats(cpu_ms=15000.0, io_ms=12000.0))   # CPU 也涨了
    little_io = T.TrendReport(points=points, shift=shift, stats=_stats(cpu_ms=4000.0, io_ms=3000.0))
    for r in (cpu_bound, little_io, T.TrendReport(points=points, shift=shift)):
        assert H.io_split(r) is None and "受害者" not in H.next_step(r) and "下一步" in H.next_step(r)


def test_jump_rows_report_both_snapshot_times_instead_of_implying_hour_start():
    from dataclasses import replace
    points = _step(20.0, 155.0)
    points[30] = replace(points[30], since="2026-11-02 05:06", until="2026-11-02 06:06")
    out = TM.trend_section(T.TrendReport(points=points, jump=T.find_jump(points)))
    assert "起始快照" in out and "结束快照" in out
    assert "2026-11-02 05:06 | 2026-11-02 06:06 | 100 | 155.0 ms" in out
    assert "未记录" in out and "按结束快照" in out
