"""gaussdb-waitevent 1.6.1 r2 第二批:基线放最前、等待事件单次平均与相邻窗口对照、读盘类等待指向 WDR 物理读排名。

全部用假 runner,不连库;快照号、时刻、次数、耗时都是虚构的中性数值。
"""
import datetime as dt
import pathlib
import re
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-waitevent" / "scripts"))
# 别的技能有同名模块(baseline / render 等);整套一起跑时先清掉,保证导入的是 waitevent 自己的
for _m in ("baseline", "render", "waitevent", "dbtime", "eventstats", "parseplan", "rangesum", "readio", "snaplist"):
    sys.modules.pop(_m, None)

import baseline  # noqa: E402
import dbtime  # noqa: E402
import eventstats  # noqa: E402
import readio  # noqa: E402
import waitevent  # noqa: E402
from common.finding import Finding, Severity  # noqa: E402

_T0 = dt.datetime(2026, 1, 1, 0, 0, 3)
_FIRST = 100
_LAST = _FIRST + 59


def _time_rows(db_s, cpu_s=None, io_s=0.0):
    vals = {"DB_TIME": db_s, "EXECUTION_TIME": db_s * 0.6, "CPU_TIME": db_s * 0.4 if cpu_s is None else cpu_s,
            "DATA_IO_TIME": io_s, "NET_SEND_TIME": 0.0, "PARSE_TIME": 0.0, "PLAN_TIME": 0.0,
            "REWRITE_TIME": 0.0, "PL_EXECUTION_TIME": 0.0, "PL_COMPILATION_TIME": 0.0}
    return [{"stat_name": k, "delta_us": str(int(v * 1e6))} for k, v in vals.items()]


def _bd(db_s, cpu_s=None, io_s=0.0):
    return dbtime.breakdown(_time_rows(db_s, cpu_s, io_s))


def _ev(cls, event, waits, wait_s):
    return {"wait_class": cls, "event": event, "waits": str(waits), "wait_us": str(int(wait_s * 1e6))}


class _Runner:
    """每小时一个快照(整点后 3 秒),编号从 _FIRST 起连续。time_for / events_for 给出以 e 结尾的窗口的数。"""

    def __init__(self, time_for=None, events_for=None):
        self.time_for = time_for or (lambda b, e: _time_rows(1000.0))
        self.events_for = events_for or (lambda b, e: [])
        self.calls = []

    def _at(self, i):
        return _T0 + dt.timedelta(hours=i - _FIRST)

    def run(self, script, values=None):
        v = dict(values or {})
        self.calls.append((script, v))
        if script == "wdr.snapshots":
            ids = sorted(range(_FIRST, _LAST + 1), reverse=True)[: int(v["limit"])]
            return [{"snapshot_id": str(i), "start_ts": self._at(i).strftime("%Y-%m-%d %H:%M:%S")} for i in ids]
        if script == "wdr.window":
            return [{"b_start": self._at(v["begin"]).strftime("%Y-%m-%d %H:%M"),
                     "e_start": self._at(v["end"]).strftime("%Y-%m-%d %H:%M"), "dur": "60"}]
        if script == "waitevent.instance_time":
            return self.time_for(v["b"], v["e"])
        if script == "waitevent.events":
            return self.events_for(v["b"], v["e"])
        raise AssertionError("没料到的脚本 %s" % script)


# ---------------------------------------------------------------- 1. 昨天同一时段放在最前面

def test_yesterday_block_comes_before_the_windows_so_a_truncated_read_still_sees_it():
    text = waitevent.render_markdown(waitevent.collect(_Runner(), snapshots=6, compare_yesterday=True))
    first_window = text.index("## 窗口 ")
    assert text.index("## 与昨天同一时段对比") < first_window
    assert "## 与昨天同一时段对比" in "\n".join(text.splitlines()[:30])


def test_default_markdown_entry_shows_the_yesterday_block(monkeypatch, capsys):
    monkeypatch.setattr(waitevent.access, "for_conn", lambda *a, **k: _Runner())
    assert waitevent.main(["-c", "x"]) == 0
    out = capsys.readouterr().out
    assert out.index("## 与昨天同一时段对比") < out.index("## 窗口 ")


# ---------------------------------------------------------------- 2. 单次平均与相邻窗口对照

def test_event_table_has_an_average_per_wait_column():
    text = waitevent._events_block([_ev("IO_EVENT", "DataFileRead", 4000, 2.0), _ev("LOCK_EVENT", "relation", 0, 1.0)])
    assert "| Event | Waits | Wait (us) | 单次平均（µs） |" in text
    assert "| DataFileRead | 4000 | 2000000 | 500.0 |" in text
    assert "| relation | 0 | 1000000 | — |" in text


def test_flat_counts_with_slower_io_reads_as_a_storage_side_signature():
    prev = [_ev("IO_EVENT", "DataFileRead", 10000, 5.0)]
    cur = [_ev("IO_EVENT", "DataFileRead", 10400, 13.0)]
    text = eventstats.render_block(prev, cur)
    assert "事件 DataFileRead：次数 10000→10400（持平），单次 500.0→1250.0 µs（×2.50）" in text
    assert eventstats.STORAGE_NOTE in text


def test_a_count_change_beyond_the_band_is_shown_as_a_percentage():
    d = eventstats.compare([_ev("IO_EVENT", "DataFileRead", 1000, 1.0)], [_ev("IO_EVENT", "DataFileRead", 1500, 1.5)])[0]
    assert "变化 +50%" in eventstats.line(d) and "×1.00" in eventstats.line(d)
    assert not eventstats.storage_like(d)


def test_an_event_missing_in_the_previous_window_is_said_not_compared():
    line = eventstats.line(eventstats.compare([], [_ev("IO_EVENT", "DataFileRead", 10, 1.0)])[0])
    assert "前一窗口没有这个事件" in line and "无法比较" in line


def test_slower_lock_waits_with_flat_counts_do_not_get_the_storage_note():
    prev, cur = [_ev("LOCK_EVENT", "relation", 100, 1.0)], [_ev("LOCK_EVENT", "relation", 100, 5.0)]
    text = eventstats.render_block(prev, cur)
    assert "×5.00" in text and eventstats.STORAGE_NOTE not in text


def test_only_the_top_events_by_wait_time_are_compared():
    cur = [_ev("LWLOCK_EVENT", "E%d" % i, 10, float(i)) for i in range(1, 7)]
    deltas = eventstats.compare(cur, cur)
    assert [d.event for d in deltas] == ["E6", "E5", "E4"][: eventstats.COMPARE_TOP]


def test_io_events_are_compared_whatever_their_rank():
    cur = [_ev("LWLOCK_EVENT", "L%d" % i, 10, 10.0 + i) for i in range(1, 5)]
    cur += [_ev("IO_EVENT", "W1", 100, 1.0), _ev("IO_EVENT", "W2", 0, 0.0)]
    deltas = eventstats.compare(cur, cur)
    names = [d.event for d in deltas]
    assert names[: eventstats.COMPARE_TOP] == ["L4", "L3", "L2"][: eventstats.COMPARE_TOP]
    assert "W1" in names and "W2" not in names and "L1" not in names


def test_a_low_ranked_io_event_with_flat_counts_and_slower_waits_gets_the_storage_note():
    prev = [_ev("LOCK_EVENT", "K%d" % i, 10, 50.0) for i in range(1, 5)] + [_ev("IO_EVENT", "W1", 1000, 1.0)]
    cur = [_ev("LOCK_EVENT", "K%d" % i, 10, 50.0) for i in range(1, 5)] + [_ev("IO_EVENT", "W1", 1020, 3.0)]
    text = eventstats.render_block(prev, cur)
    assert "另加其余 IO 类事件 1 个" in text and "事件 W1：次数 1000→1020（持平）" in text
    assert eventstats.STORAGE_NOTE in text


def test_extra_io_rows_are_capped():
    cur = [_ev("LOCK_EVENT", "K%d" % i, 10, 900.0) for i in range(1, 4)]
    cur += [_ev("IO_EVENT", "W%d" % i, 10, 1.0 + i) for i in range(eventstats.IO_EXTRA_MAX + 5)]
    _, extra = eventstats.pick(cur)
    assert len(extra) == eventstats.IO_EXTRA_MAX


def test_markdown_compares_each_window_with_the_one_before_but_not_the_first():
    def events_for(b, e):
        return [_ev("IO_EVENT", "DataFileRead", 10000, 5.0 if e < _LAST else 12.0)]
    text = waitevent.render_markdown(waitevent.collect(_Runner(events_for=events_for), snapshots=3))
    assert text.count("### 与前一窗口对照") == 1
    assert "单次 500.0→1200.0 µs（×2.40）" in text and eventstats.STORAGE_NOTE in text


def test_no_comparison_against_a_window_that_crossed_a_restart():
    def time_for(b, e):
        return [dict(r, delta_us="-1") for r in _time_rows(1.0)] if e == _LAST - 1 else _time_rows(1000.0)
    rep = waitevent.collect(_Runner(time_for=time_for, events_for=lambda b, e: [_ev("IO_EVENT", "DataFileRead", 9, 1.0)]),
                            snapshots=3)
    assert "### 与前一窗口对照" not in waitevent.render_markdown(rep)


# ---------------------------------------------------------------- 3. 读盘类等待

def test_read_waits_over_the_share_threshold_are_a_warning():
    found = readio.judge(_bd(1000.0), [_ev("IO_EVENT", "DataFileRead", 100, 150.0)])
    assert [(f.code, f.severity) for f in found] == [(readio.CODE, Severity.WARN)]
    assert "15.0%" in found[0].value and "受害者" in found[0].evidence


def test_read_waits_near_the_top_of_the_events_trigger_even_below_the_share_threshold():
    events = [_ev("LWLOCK_EVENT", "SomeLock", 10, 70.0), _ev("IO_EVENT", "DataFileRead", 100, 60.0)]
    found = readio.judge(_bd(1000.0), events)
    assert [(f.code, f.severity) for f in found] == [(readio.CODE, Severity.NOTICE)]
    assert "排第 2" in found[0].evidence


def test_a_jump_from_the_previous_window_is_a_warning():
    found = readio.judge(_bd(1000.0), [_ev("IO_EVENT", "DataFileRead", 10, 50.0)] + [_ev("X", "e%d" % i, 1, 60.0) for i in range(3)],
                         _bd(1000.0), [_ev("IO_EVENT", "DataFileRead", 10, 10.0)])
    assert found and found[0].severity == Severity.WARN and "涨到约 5.0 倍" in found[0].evidence


def test_small_read_waits_ranked_first_are_quiet():
    assert readio.judge(_bd(1000.0), [_ev("IO_EVENT", "DataFileRead", 10, 40.0)]) == []


def test_idle_restarted_and_contradictory_windows_are_not_judged():
    heavy = [_ev("IO_EVENT", "DataFileRead", 10, 300.0)]
    assert readio.judge(_bd(1000.0), heavy, idle=True) == []
    restarted = dbtime.breakdown([dict(r, delta_us="-1") for r in _time_rows(1000.0)])
    assert readio.judge(restarted, heavy) == []
    assert readio.judge(_bd(1000.0, cpu_s=900.0), heavy) == []


def test_read_events_are_matched_by_name_not_by_class():
    assert readio.read_us([_ev("IO_EVENT", "WALWrite", 1, 9.0), _ev("IO_EVENT", "datafileprefetch", 1, 2.0)]) == 2000000


def _finding(code):
    return Finding("DB Time", code, Severity.WARN, "m", "v", "t", "e")


def test_io_next_step_points_at_wdr_physical_reads_and_topsql_once():
    win = waitevent.Window(begin=41, end=42, label="2026-01-02 10:00:03 → 2026-01-02 11:00:03", breakdown=None, events=[])
    text = "\n".join(waitevent._next_steps([_finding("DBTIME_IO_HEAVY"), _finding(readio.CODE)], win))
    assert text.count("`gaussdb-wdr collect --begin 41 --end 42 --focus top-sql`") == 1
    assert "`gaussdb-topsql --from '2026-01-02 10:00' --to '2026-01-02 11:00' --by self`" in text
    assert "物理读" in text and "受害者" in text


def test_io_next_step_without_a_window_keeps_only_skill_names():
    text = "\n".join(waitevent._next_steps([_finding(readio.CODE)], None))
    assert "{" not in text and "--begin" not in text and "--from" not in text
    assert "`gaussdb-wdr collect --focus top-sql`" in text


def test_wdr_collect_accepts_the_focus_value_used_in_the_next_step():
    src = (_ROOT / "skills" / "gaussdb-wdr" / "scripts" / "wdr.py").read_text(encoding="utf-8")
    choices = re.search(r'add_argument\("--focus", choices=\[(.*?)\]', src).group(1)
    assert '"top-sql"' in choices
    assert "--focus top-sql" in waitevent._IO_STEP


def _baseline(today_io, yday_io):
    return baseline.Baseline("x", _bd(1000.0, io_s=today_io), 3600.0, (1, 2), "y", _bd(1000.0, io_s=yday_io), 3600.0)


def test_data_io_far_above_yesterday_points_at_the_same_two_places():
    hint = readio.yesterday_hint(_baseline(120.0, 30.0), "`W`", "`T`")
    assert "约为昨天同一时段的 4.0 倍" in hint and "`W`" in hint and "`T`" in hint


def test_data_io_close_to_yesterday_gives_no_hint():
    assert readio.yesterday_hint(_baseline(120.0, 100.0), "`W`", "`T`") == ""
    assert readio.yesterday_hint(None, "`W`", "`T`") == ""


def test_markdown_puts_the_yesterday_io_hint_next_to_the_baseline():
    def time_for(b, e):
        return _time_rows(1000.0, io_s=200.0 if e == _LAST else 50.0)
    text = waitevent.render_markdown(waitevent.collect(_Runner(time_for=time_for), snapshots=2, compare_yesterday=True))
    assert "`gaussdb-wdr collect --begin %d --end %d --focus top-sql`" % (_LAST - 1, _LAST) in text
    assert text.index("约为昨天同一时段的 4.0 倍") < text.index("## 窗口 ")
