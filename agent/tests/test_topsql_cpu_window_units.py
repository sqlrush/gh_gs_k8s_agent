"""Top SQL:「谁最吃 CPU」按纯 CPU 时间排;时段榜窗口退回时醒目提示(纯函数 + 假 runner,不连库)。

1.6.1 回放评测 CPU-3 暴露的两处:
  ① 口径:SKILL.md 把「实际消耗 CPU 最多」对到 `--by self`,而 self = CPU + 数据 IO。诱饵语句 IO 占 93%,
     按 self 排第一;真正吃 CPU 的语句被盖住。问 CPU 要按纯 CPU 时间排(`--by cpu`),标题写清各口径含义。
  ② 窗口退回:`--window 10m` 时 WDR 快照一小时一个,起点退回到 66 分钟前的快照(timewin.cover 的设计:
     取不晚于起点的最近一个时刻)。这一点是预期的,但两件事不是:
       · 起点快照的取数**没截断**(返回行数 < 取数宽度)时,起点里没有的语句就是那一刻调用为零
         (取数脚本 HAVING calls > 0),应按「窗口内新出现」整条计入排名,而不是丢进「增量未知」;
       · 窗口宽出好几倍、或有语句增量未知时,表格上方要醒目提示退回到了多久之前、几条增量未知,并给出换窗口的建议。
下面的数取 CPU-3 的形状:诱饵 3071845529 IO 重,1128830467 CPU 重。
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-topsql" / "scripts"
for _m in ("delta", "span", "render", "topsql", "waits", "participant_counts"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import delta as D  # noqa: E402
import span as SP  # noqa: E402
import topsql  # noqa: E402
from common import access  # noqa: E402

DECOY, HOT = "3071845529", "1128830467"
P = D.participant_counts.Participant


def counters(calls, elapsed, cpu, io, query="select * from trade.t_order where id = ?"):
    member = P("dn", "app", calls, round(elapsed * 1e6), 0, round(cpu * 1e6), round(io * 1e6))
    return D.Counters(calls, elapsed, 0, query, cpu, io, (member,))


def db_row(sid, calls, total, cpu, io, query="select * from trade.t_order where id = ?"):
    return {"unique_sql_id": sid, "query": query, "calls": str(calls), "total_sec": str(total),
            "avg_ms": "1", "rows": "0", "cpu_sec": str(cpu), "io_sec": str(io), "rows_written": "0",
            "user_name": "app",
            "participant_counters": [["dn", "app", calls, round(total * 1e6), 0, round(cpu * 1e6), round(io * 1e6)]]}


# ---------------------------------------------------------------- ① 纯 CPU 口径

def test_cpu_is_a_sort_key_that_orders_by_cpu_time_alone():
    assert topsql._SORT_COLS["cpu"] == "cpu_time DESC", "不含数据 IO —— 那是 self 的口径"
    assert "cpu" in topsql.SORT_KEYS and "cpu" in D.DELTA_SORT_KEYS
    assert "data_io_time" not in topsql._SORT_COLS["cpu"]


def test_window_ranking_by_cpu_puts_the_cpu_heavy_statement_above_the_io_heavy_decoy():
    before = D.Sample("t0", {DECOY: counters(100, 10.0, 1.0, 8.0), HOT: counters(10, 1.0, 0.9, 0.0)})
    after = D.Sample("t1", {DECOY: counters(1100, 130.0, 9.0, 116.0), HOT: counters(1010, 101.0, 90.9, 2.0)})
    by_self = D.diff(before, after, 600, by="self")
    assert [r.sql_id for r in by_self.rows] == [DECOY, HOT], "self = CPU + 数据 IO,诱饵 IO 重排第一"
    by_cpu = D.diff(before, after, 600, by="cpu")
    assert [r.sql_id for r in by_cpu.rows] == [HOT, DECOY]
    hot = by_cpu.rows[0]
    assert hot.cpu_sec == pytest.approx(90.0) and hot.self_sec == pytest.approx(92.0)


def test_window_ranking_by_cpu_refuses_when_no_endpoint_has_cpu_counters():
    old = lambda calls: D.Counters(calls, float(calls), 0, "q", None, None,  # noqa: E731
                                   (P("dn", "app", calls, calls * 10 ** 6, 0, None, None),))
    with pytest.raises(ValueError, match="CPU"):
        D.diff(D.Sample("t0", {"a": old(1)}), D.Sample("t1", {"a": old(5)}), 60, by="cpu")


def test_delta_table_shows_a_cpu_column_and_names_the_ranking():
    before = D.Sample("t0", {DECOY: counters(100, 10.0, 1.0, 8.0), HOT: counters(10, 1.0, 0.9, 0.0)})
    after = D.Sample("t1", {DECOY: counters(1100, 130.0, 9.0, 116.0), HOT: counters(1010, 101.0, 90.9, 2.0)})
    out = topsql.delta_table("Top SQL", D.diff(before, after, 600, by="cpu"), "cpu")
    assert "窗口内CPU(s)" in out and "窗口内CPU+IO(s)" in out
    assert "| 90.00 |" in out
    assert "只算 CPU" in out and "不含数据 IO" in out


class CumulativeRunner:
    def __init__(self):
        self.calls = []

    def run(self, script, params=None):
        self.calls.append((script, dict(params or {})))
        if script != "topsql.top_sql":
            raise access.QueryError("script %s not prepared" % script)
        rows = [db_row(DECOY, 1100, 130.0, 9.0, 116.0), db_row(HOT, 1010, 101.0, 90.9, 2.0)]
        key = {"cpu_time DESC": lambda r: -float(r["cpu_sec"])}.get(params["order"], lambda r: -float(r["total_sec"]))
        return sorted(rows, key=key)[:int(params["limit"])]


@pytest.fixture()
def rdir(monkeypatch, tmp_path):
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(tmp_path))
    monkeypatch.setattr(topsql.common.config, "resolved_name", lambda c: "og")
    return tmp_path


def _main(monkeypatch, runner, argv):
    monkeypatch.setattr(topsql.access, "for_conn", lambda *a, **k: runner)
    return topsql.main(["-c", "og"] + argv)


def test_cumulative_board_by_cpu_orders_by_cpu_time_and_says_what_it_counts(rdir, monkeypatch, capsys):
    r = CumulativeRunner()
    assert _main(monkeypatch, r, ["--by", "cpu", "--limit", "5"]) == 0
    out, _ = capsys.readouterr()
    assert ("topsql.top_sql", {"order": "cpu_time DESC", "limit": 5 + topsql.syssql.SCREEN_MARGIN}) in r.calls
    title = next(line for line in out.splitlines() if line.startswith("## "))
    assert "cpu" in title and "CPU 时间" in title and "不含数据 IO" in title
    assert "| CPU_S |" in out and "| CPU+IO_S |" in out
    assert out.index(HOT) < out.index(DECOY)


@pytest.mark.parametrize("by,words", [("self", ("CPU", "数据 IO")), ("time", ("等待",)), ("avg", ("调用次数",))])
def test_every_ranking_title_says_what_the_key_means(by, words):
    label = topsql.by_meaning(by)
    assert all(w in label for w in words), label


def test_self_title_no_longer_reads_as_pure_cpu():
    assert "数据 IO" in topsql.by_meaning("self") and "数据 IO" in topsql.by_meaning("self_avg")


def test_skill_doc_maps_cpu_questions_to_by_cpu_not_by_self():
    doc = (_ROOT / "skills" / "gaussdb-topsql" / "SKILL.md").read_text(encoding="utf-8")
    cpu_line = next(line for line in doc.splitlines() if "实际消耗 CPU 最多" in line)
    assert "--by cpu" in cpu_line and "--by self" not in cpu_line
    self_line = next(line for line in doc.splitlines() if "-> `--by self`" in line)
    assert "数据 IO" in self_line


# ---------------------------------------------------------------- ② 起点取数没截断 → 起点里没有 = 那一刻为零

def test_from_rows_marks_a_sample_complete_only_when_fewer_rows_than_the_width_came_back():
    rows = [db_row(DECOY, 1, 1.0, 0.1, 0.1), db_row(HOT, 1, 1.0, 0.1, 0.1)]
    assert D.from_rows("t", rows, width=3).complete is True
    assert D.from_rows("t", rows, width=2).complete is False, "取满了宽度:后面可能还有,不能断言没有"
    assert D.from_rows("t", rows).complete is False, "不知道宽度就不断言"


def test_an_empty_start_is_never_taken_as_complete():
    """快照里一条语句都没有(WDR 没采语句级数据)时,不能把终点每条语句的全部累计值都当成窗口内新出现。"""
    assert D.from_rows("t", [], width=5000).complete is False


def test_a_statement_missing_from_a_complete_start_is_measured_as_new_in_full():
    before = D.Sample("t0", {DECOY: counters(100, 10.0, 1.0, 8.0)}, complete=True)
    after = D.Sample("t1", {DECOY: counters(1100, 130.0, 9.0, 116.0), HOT: counters(1000, 100.0, 90.0, 2.0)})
    res = D.diff(before, after, 3960, by="cpu")
    assert res.endpoint_observations == ()
    hot = res.rows[0]
    assert (hot.sql_id, hot.is_new, hot.calls) == (HOT, True, 1000)
    assert (hot.total_sec, hot.cpu_sec, hot.self_sec) == (pytest.approx(100.0), pytest.approx(90.0), pytest.approx(92.0))


def test_a_statement_missing_from_a_truncated_start_stays_unknown():
    before = D.Sample("t0", {DECOY: counters(100, 10.0, 1.0, 8.0)}, complete=False)
    after = D.Sample("t1", {DECOY: counters(1100, 130.0, 9.0, 116.0), HOT: counters(1000, 100.0, 90.0, 2.0)})
    res = D.diff(before, after, 3960, by="cpu")
    assert [r.sql_id for r in res.rows] == [DECOY]
    obs, = res.endpoint_observations
    assert (obs.sql_id, obs.window_status) == (HOT, "end_only")
    assert res.unknown_count == 1 and res.unknown_at_least is False


def test_the_complete_flag_survives_the_baseline_file(tmp_path):
    path = tmp_path / "b.json"
    D.save_baseline(path, D.Sample("20261208T160000Z", {HOT: counters(1, 1.0, 0.5, 0.1)}, complete=True))
    D.save_baseline(path, D.Sample("20261208T161000Z", {HOT: counters(2, 2.0, 1.0, 0.2)}))
    first, second = D.load_history(path)
    assert first.complete is True and second.complete is False


def test_a_baseline_written_before_the_flag_existed_is_read_as_not_complete(tmp_path):
    path = tmp_path / "b.json"
    path.write_text(json.dumps({"samples": [{"at": "20261208T160000Z", "rows": {"1": {"calls": 1, "total_sec": 1.0,
                                                                                     "rows": 0}}}]}), encoding="utf-8")
    assert D.load_history(path)[0].complete is False


def test_a_snapshot_endpoint_is_complete_when_it_came_back_short_of_the_width():
    class R:
        def run(self, script, params):
            return [db_row(DECOY, 1, 1.0, 0.1, 0.1)]
    point = SP.timewin.Point("snapshot", dt.datetime(2026, 12, 8, 23, 37), 9221)
    assert SP.fetch(R(), point, 5000, lambda: None).complete is True
    assert SP.fetch(R(), point, 1, lambda: None).complete is False


def test_the_live_sample_is_complete_when_it_came_back_short_of_the_width():
    s = topsql._sample(CumulativeRunner(), "20261208T164302Z")
    assert s.complete is True and set(s.rows) == {DECOY, HOT}


# ---------------------------------------------------------------- ② 窗口退回的醒目提示与换窗口建议

NOW = "2026-12-09 00:43:02"
HOURLY = {9221: "2026-12-08 23:37:00", 9222: "2026-12-09 00:37:00"}


class SpanRunner:
    """CPU-3 的形状:快照一小时一个;23:37 那一刻 1128830467 还没跑过(起点取数里没有它)。"""

    SNAP_ROWS = {9221: [db_row(DECOY, 100, 10.0, 1.0, 8.0)],
                 9222: [db_row(DECOY, 1000, 120.0, 8.0, 106.0), db_row(HOT, 900, 90.0, 81.0, 1.8)],
                 9223: [db_row(DECOY, 1050, 125.0, 8.5, 111.0), db_row(HOT, 950, 95.0, 85.5, 1.9)]}

    def __init__(self, snaps=None):
        self.snaps = HOURLY if snaps is None else snaps
        self.calls = []

    def run(self, script, params):
        self.calls.append((script, dict(params)))
        if script == "health.live_counters":
            return [{"item": "now", "value": NOW}, {"item": "postmaster_start", "value": "2026-11-20 08:00:00"}]
        if script == "wdr.snapshots":
            return [{"snapshot_id": str(i), "start_ts": ts, "end_ts": ts} for i, ts in self.snaps.items()]
        if script == "topsql.snap_statement":
            return self.SNAP_ROWS[params["snap"]][:int(params["limit"])]
        if script == "topsql.top_sql":
            return [db_row(DECOY, 1100, 130.0, 9.0, 116.0), db_row(HOT, 1000, 100.0, 90.0, 2.0)]
        raise access.QueryError("script %s not prepared" % script)


def _first_table_row(out):
    return out.index("| # |")


def test_a_widened_window_is_flagged_above_the_table_with_a_narrower_window_to_try(rdir, monkeypatch, capsys):
    assert _main(monkeypatch, SpanRunner(), ["--window", "10m", "--by", "cpu"]) == 0
    out, _ = capsys.readouterr()
    assert "窗口退回到了 66 分钟前" in out and "快照 9221" in out
    assert out.index("窗口退回到了") < _first_table_row(out), "要在表格上方,一眼看到"
    assert "`--window 6m`" in out, "最近一个晚于起点的快照 9222 在 6 分 2 秒前:建议 6m,起点就会落在它上面"
    assert out.index(HOT) < out.index(DECOY), "起点取数没截断:起点里没有 = 那一刻为零,整条计入排名"
    assert "增量未知" not in out
    rep = json.loads(next((rdir / "topsql" / "og").glob("*.cpu.span.json")).read_text(encoding="utf-8"))
    assert "窗口退回到了 66 分钟前" in rep["window_warning"]
    hot = next(r for r in rep["rows"] if r["sql_id"] == HOT)
    assert hot["is_new"] is True and hot["cpu_sec"] == pytest.approx(90.0)


def test_a_truncated_start_counts_the_unknown_statements_in_the_warning(rdir, monkeypatch, capsys):
    monkeypatch.setattr(SP, "START_WIDTH", 1)
    assert _main(monkeypatch, SpanRunner(), ["--window", "10m", "--by", "cpu"]) == 0
    out, _ = capsys.readouterr()
    head = out[:_first_table_row(out)]
    assert "窗口退回到了 66 分钟前" in head and "有 1 条语句增量未知" in head
    assert "### 窗口增量未知的 SQL" in out and out.index(HOT) > _first_table_row(out)


def test_without_a_nearer_point_the_warning_points_to_since_last(rdir, monkeypatch, capsys):
    assert _main(monkeypatch, SpanRunner(snaps={9221: HOURLY[9221]}), ["--window", "10m", "--by", "cpu"]) == 0
    out, _ = capsys.readouterr()
    head = out[:_first_table_row(out)]
    assert "窗口退回到了 66 分钟前" in head and "--since-last" in head and "--window 6m" not in head


def test_a_window_that_fits_gets_no_warning(rdir, monkeypatch, capsys):
    assert _main(monkeypatch, SpanRunner(), ["--window", "5m", "--by", "cpu"]) == 0
    out, _ = capsys.readouterr()
    assert "快照 9222" in out and "窗口退回" not in out and "注意" not in out
    rep = json.loads(next((rdir / "topsql" / "og").glob("*.cpu.span.json")).read_text(encoding="utf-8"))
    assert rep["window_warning"] == ""


def test_a_past_span_suggests_a_later_from_instead_of_a_window(rdir, monkeypatch, capsys):
    # 收到 00:37 后仍覆盖所问 5 分钟里的 3 分钟(过半);不过半时不给重跑,见 test_topsql_rerun_units
    argv = ["--from", "2026-12-09 00:35", "--to", "2026-12-09 00:40", "--by", "time"]
    assert _main(monkeypatch, SpanRunner(snaps={**HOURLY, 9223: "2026-12-09 00:41:00"}), argv) == 0
    out, _ = capsys.readouterr()
    head = out[:_first_table_row(out)]
    assert "窗口起点退回到了" in head and "--from '2026-12-09 00:37:00'" in head and "--window" not in head


def test_the_warning_helper_is_quiet_for_a_narrow_complete_window():
    tw = SP.timewin
    start = tw.Point("snapshot", dt.datetime(2026, 12, 9, 0, 37), 9222)
    end = tw.Point("live", dt.datetime(2026, 12, 9, 0, 43, 2))
    cov = tw.Coverage(dt.datetime(2026, 12, 9, 0, 38, 2), end.at, start, end, True, "n")
    assert SP.window_warning(cov, [start], 0, False, window_mode=True) == ""
    assert "有 3 条以上语句增量未知" in SP.window_warning(cov, [start], 3, True, window_mode=True)
