"""SQL 优化:此刻还没结束的那一次、统计行数少估的说法、对比窗口按快照时刻(1.6.1 r2)。

起因(都是通用机制):
  · Current Stats / Trend / Plan Changes 只算已结束的执行。此刻有一次已经跑了平时十几倍还没结束,报告照样写
    「是之前的 1.0 倍」「计划没变过」,模型读成「没变慢」。钉住:找到正在执行的会话时,Trend 写明已运行多久、
    是已结束执行平均的几倍、不在统计里;Plan Changes 按节点结构比运行态计划与最近一次记下的计划;台账也带上。
  · 统计记成 0 行的表,新鲜度判定、限制说明仍按页数偏离写「表在上次 ANALYZE 之后长大了」,和台账、
    gaussdb-health 的说法(ANALYZE 时数据尚未可见)对不上。钉住:三处同一个判定(common/statsrows.py),
    Statistics Freshness 表补 RELTUPLES 列。
  · 快照不在整点时,起点前后的对比窗口按整点取会各宽出一小时。钉住:用起点那一段的起始快照时刻作边界。
"""
import dataclasses
import datetime as dt
import pathlib
import sys
from types import SimpleNamespace

_ROOT = pathlib.Path(__file__).resolve().parents[1]
for _m in ("render", "sqltrend", "sqltrendmd", "trendhint", "sqlinflight", "ledgerfacts", "catalog", "evidence"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))
sys.path.insert(0, str(_ROOT))

import catalog as C  # noqa: E402
import evidence as E  # noqa: E402
import sqlinflight as I  # noqa: E402
import ledgerfacts as LF  # noqa: E402
import sqltrend as T  # noqa: E402
import sqltrendmd as TM  # noqa: E402
import trendhint as H  # noqa: E402
from common import dbclock, runclock, statsrows  # noqa: E402
from common import kernel_funcs as kf  # noqa: E402

_HASH = ("HashAggregate  (cost=1.00..2.00 rows=10 width=8)\n"
         "  ->  Hash Left Join  (cost=1.00..2.00 rows=10 width=8)\n"
         "        Hash Cond: (a.k = b.k)\n"
         "        ->  Seq Scan on big_a a  (cost=0.00..1.00 rows=10 width=8)\n"
         "        ->  Hash  (cost=1.00..1.00 rows=10 width=8)\n"
         "              ->  Index Scan using idx_b2 on big_b b  (cost=0.00..1.00 rows=10 width=8)\n")
_NEST = ("HashAggregate  (cost=1.00..2.00 rows=1 width=8)\n"
         "  ->  Nested Loop Left Join  (cost=0.00..2.00 rows=1 width=8)\n"
         "        ->  Seq Scan on big_a a  (cost=0.00..1.00 rows=1 width=8)\n"
         "              Filter: (d = $1)\n"
         "        ->  Index Scan using idx_b1 on big_b b  (cost=0.00..1.00 rows=1 width=8)\n")


def _hist(*rows):
    return T.parse_history([{"hour": h, "runs": "1", "avg_ms": "1000", "max_ms": "1000", "plan_sig": "s",
                             "query_plan": plan} for h, plan in rows])


def _trend(history=(), avg_ms=400_000.0):
    stats = T.Stats(calls=9, avg_ms=avg_ms, max_ms=avg_ms, min_ms=avg_ms, total_ms=9 * avg_ms, cpu_ms=0, io_ms=0)
    return T.TrendReport(stats=stats, history=history)


# --- 在途执行 ------------------------------------------------------------------

def test_nodes_keep_operators_and_drop_estimates_and_detail_lines():
    assert I.nodes(_NEST) == ("HashAggregate", "Nested Loop Left Join", "Seq Scan on big_a a",
                              "Index Scan using idx_b1 on big_b b")
    assert I.nodes("Datanode Name: dn_1\n  ->  Seq Scan on t  (cost=0..1 rows=1 width=4)") == ("Seq Scan on t",)
    # statement_history 的计划首行是报头,根节点在第二行:不能把根节点丢了(否则同一个计划也比成「不同」)
    assert I.nodes("Datanode Name: dn_1\n" + _NEST) == I.nodes(_NEST)


def test_latest_plan_follows_the_signature_when_only_changes_carry_the_text():
    rows = [{"hour": "2026-11-01 08:00", "runs": "1", "avg_ms": "1", "max_ms": "1", "plan_sig": "h",
             "query_plan": "Datanode Name: dn_1\n" + _HASH},
            {"hour": "2026-11-02 08:00", "runs": "1", "avg_ms": "1", "max_ms": "1", "plan_sig": "h", "query_plan": ""}]
    trend = _trend(T.parse_history(rows))
    inf = I.build(trend, 77, "2026-11-03 08:00:00", "2026-11-03 09:00:00", _HASH)
    assert inf.plan_hour == "2026-11-02 08:00" and inf.same_plan is True
    assert inf.before_nodes[0] == "HashAggregate"


def test_build_times_the_running_one_against_finished_runs_and_compares_plans():
    trend = _trend(_hist(("2026-11-01 08:00", _HASH), ("2026-11-02 08:00", _HASH)))
    inf = I.build(trend, 77, "2026-11-03 08:00:00+08", "2026-11-03 09:30:00", _NEST)
    assert inf.running_s == 5400 and round(inf.ratio, 1) == 13.5
    assert inf.plan_hour == "2026-11-02 08:00" and inf.same_plan is False
    assert "Hash Left Join" in inf.before_nodes and "Nested Loop Left Join" in inf.now_nodes
    same = I.build(trend, 77, "2026-11-03 08:00:00", "2026-11-03 08:05:00", _HASH)
    assert same.same_plan is True and same.ratio < I.SLOW_RATIO


def test_trend_line_says_it_is_not_in_the_statistics_and_flags_a_slow_one():
    trend = _trend(_hist(("2026-11-02 08:00", _HASH)))
    slow = I.trend_line(I.build(trend, 77, "2026-11-03 08:00:00", "2026-11-03 09:30:00", _NEST))
    assert "**此刻还有一次执行没结束**:会话 pid=77 从 2026-11-03 08:00:00 开始执行这条语句" in slow
    assert "已运行 1 小时 30 分(约 5400 秒),是已结束执行单次平均 400.00 s 的 13.5 倍" in slow
    assert "不在上面的平均耗时、倍数与逐日表里" in slow and "明显比平时慢" in slow
    calm = I.trend_line(I.build(trend, 77, "2026-11-03 08:00:00", "2026-11-03 08:10:00", _HASH))
    assert "1.5 倍" in calm and "明显比平时慢" not in calm
    early = I.build(trend, 77, "2026-11-03 08:00:00.400000+08", "2026-11-03 08:00:00", _HASH)
    assert early.running_s == 0 and I.trend_line(early) == ""            # 还没跑到平均耗时:不说
    assert I.ledger_sentence(T.TrendReport(inflight=early)) == ""
    fast = I.build(_trend(_hist(("2026-11-02 08:00", _HASH)), avg_ms=3.9), 77, "2026-11-03 08:00:00",
                   "2026-11-03 08:00:01", _HASH)
    assert round(fast.ratio) == 256 and I.trend_line(fast) == ""       # 秒级精度量不了毫秒级语句:不报「几百倍」
    blind = I.build(_trend(avg_ms=3.9), 77, "2026-11-03 08:00:00", "", "")
    assert I.trend_line(blind) == ""                                    # 算不出时长、平时又很快:只是碰上一次在跑
    assert "节点结构相同**" in I.plan_line(fast) and "不在计划形状上" not in I.plan_line(fast)   # 说不了快慢:只比计划
    assert "开始时刻没取到" in I.trend_line(I.build(trend, 77, "", "", ""))
    assert "数据库此刻时间没取到" in I.trend_line(I.build(trend, 77, "2026-11-03 08:00:00", "", ""))
    assert I.trend_line(None) == ""


def test_plan_line_lists_both_node_sets_when_the_running_plan_differs():
    trend = _trend(_hist(("2026-11-02 08:00", _HASH)))
    diff = I.plan_line(I.build(trend, 77, "2026-11-03 08:00:00", "2026-11-03 09:30:00", _NEST))
    assert "与 2026-11-02 08:00 记下的计划节点结构不同**" in diff
    assert "`HashAggregate / Hash Left Join / Seq Scan on big_a a / Hash / Index Scan using idx_b2 on big_b b`" in diff
    assert "此刻是 `HashAggregate / Nested Loop Left Join" in diff and "统计信息(Statistics Freshness)" in diff
    same = I.plan_line(I.build(trend, 77, "2026-11-03 08:00:00", "2026-11-03 09:30:00", _HASH))
    assert "节点结构相同**" in same and "不在计划形状上" in same
    assert I.plan_line(I.build(_trend(), 77, "2026-11-03 08:00:00", "2026-11-03 09:30:00", _NEST)) == ""


_OTHER = ("Index Scan using pk_other on other_t  (cost=0.00..8.00 rows=1 width=8)\n"
          "  Index Cond: (k = $1)\n")


def test_a_runtime_plan_of_another_statement_is_flagged_not_compared():
    """按 sql_id 找到会话后,取计划时它已经在跑下一条:扫的表都不一样,不能说成「换了计划」。"""
    trend = _trend(_hist(("2026-11-02 08:00", _HASH)))
    inf = I.build(trend, 77, "2026-11-03 08:00:00", "2026-11-03 09:30:00", _OTHER)
    assert inf.foreign and inf.same_plan is None
    line = I.plan_line(inf)
    assert "取到的运行态计划扫的是 other_t,和 2026-11-02 08:00 记下的这条语句的计划(扫 big_a、big_b)对不上**" in line
    assert "节点结构不同" not in line and "换了计划" not in line
    r = T.TrendReport(stats=trend.stats, history=trend.history, inflight=inf)
    tr = SimpleNamespace(trend=r, runtime_plan=_OTHER, runtime_plan_pid=77, runtime_note="")
    assert LF.runtime_sentence(tr) == "" and "未比较" in I.ledger_sentence(r)
    sys.modules.pop("tunemd", None)
    import tunemd
    assert "这份运行态计划不是这条语句的" in tunemd.runtime_section(tr)
    assert I.build(trend, 77, "", "", _NEST).foreign is False          # 同一批表、换了连接方式:照比


def test_report_carries_the_inflight_lines_and_json_rounds_the_ratio():
    trend = _trend(_hist(("2026-11-02 08:00", _HASH)))
    r = T.TrendReport(stats=trend.stats, history=trend.history,
                      inflight=I.build(trend, 77, "2026-11-03 08:00:00", "2026-11-03 09:30:00", _NEST))
    out = TM.report(r)
    trend_part = out[out.index("## Trend"):out.index("## Plan Changes")]
    assert "此刻还有一次执行没结束" in trend_part                       # 趋势暂不可得时也说
    assert "节点结构不同" in out[out.index("## Plan Changes"):]
    assert TM.to_dict(r)["inflight"]["ratio"] == 13.5


def test_ledger_sentence_follows_the_plan_summary():
    trend = _trend(_hist(("2026-11-02 08:00", _HASH)))
    r = T.TrendReport(stats=trend.stats, history=trend.history,
                      inflight=I.build(trend, 77, "2026-11-03 08:00:00", "2026-11-03 09:30:00", _NEST))
    text = LF.with_facts("计划证据", SimpleNamespace(trend=r, runtime_plan="", runtime_plan_pid=0))
    assert text.startswith("计划证据。在途执行(实测,未结束,不在 Current Stats / Trend 的统计里):会话 pid=77")
    assert "13.5 倍" in text and "节点结构不同(记下的是 HashAggregate / Hash Left Join" in text
    assert I.ledger_sentence(T.TrendReport()) == ""


@dataclasses.dataclass(frozen=True)
class _Tr:
    runtime_plan_pid: int
    runtime_plan: str
    trend: object
    runtime_query_start: str = ""


def _profile_clock(monkeypatch, offset):
    monkeypatch.setattr(dbclock, "offset_for", lambda instance=None: offset)
    monkeypatch.setattr(dbclock, "utc_now", lambda: dt.datetime(2026, 11, 3, 1, 30, 0))     # 偏移 8h:库此刻 = 09:30


def test_attach_uses_the_recorded_query_start_and_the_profile_clock_without_calls(monkeypatch):
    _profile_clock(monkeypatch, dt.timedelta(hours=8))
    trend = _trend(_hist(("2026-11-02 08:00", _HASH)))
    tr = _Tr(runtime_plan_pid=77, runtime_plan=_NEST, trend=trend, runtime_query_start="2026-11-03 08:00:00+08")
    out = I.attach(tr)                                                  # 不带 runner:结构上就不会多调用
    assert out.trend.inflight.running_s == 5400 and out.trend.inflight.same_plan is False
    assert tr.trend.inflight is None                                    # 原对象不动
    idle = _Tr(runtime_plan_pid=0, runtime_plan="", trend=trend)
    assert I.attach(idle) is idle


def test_without_a_profile_offset_the_running_time_is_not_guessed(monkeypatch):
    _profile_clock(monkeypatch, None)                                   # 档案里没有偏移:不查库,也不拿本机钟算
    trend = _trend(_hist(("2026-11-02 08:00", _HASH)))
    out = I.attach(_Tr(runtime_plan_pid=77, runtime_plan=_NEST, trend=trend, runtime_query_start="2026-11-03 08:00:00"))
    assert out.trend.inflight.running_s is None and out.trend.inflight.same_plan is False
    assert "已运行多久算不出" in I.trend_line(out.trend.inflight)


def test_runtime_lookup_keeps_the_query_start_it_already_fetched(monkeypatch):
    sys.modules.pop("tuneruntime", None)
    import tuneruntime
    calls = []
    monkeypatch.setattr(kf, "probe", lambda runner: SimpleNamespace(has_explain=True, explain_args="bigint"))
    monkeypatch.setattr(kf, "active_session_for_sql", lambda runner, sql_id: (
        calls.append("active_pid"), kf.Session(pid=42, query="select 1", query_start="2026-11-03 08:00:00+08"))[1])
    monkeypatch.setattr(kf, "runtime_plan", lambda runner, pid, args: (calls.append("runtime_plan"), "Nested Loop")[1])
    monkeypatch.setattr(kf, "session_by_pid", lambda runner, pid: calls.append("session_by_pid"))
    rt = tuneruntime.runtime_plan_for(object(), "1")
    assert rt == ("Nested Loop", 42, "") and rt.query_start == "2026-11-03 08:00:00+08"
    assert calls == ["active_pid", "runtime_plan"]                     # 不再为开始时刻多调一次
    assert tuneruntime.fields(rt)["runtime_query_start"] == "2026-11-03 08:00:00+08"
    assert tuneruntime.fields(("p", 1, ""))["runtime_query_start"] == ""      # 单测替身给的普通三元组


# --- 统计行数少估 ----------------------------------------------------------------

def test_statsrows_judges_zero_and_undercount_the_same_way_as_health():
    assert statsrows.kind(0, 50000) == statsrows.KIND_ZERO
    assert statsrows.kind(1000, 50000) == statsrows.KIND_UNDER
    assert statsrows.kind(40000, 50000) == "" and statsrows.kind(0, 500) == ""
    assert "统计行数 0、实际约 50000 行(优化器会按约 1 行估)—— ANALYZE 时数据尚未可见" in statsrows.text(0, 50000)
    assert "少估约 50 倍" in statsrows.text(1000, 50000) and statsrows.text(40000, 50000) == ""


def _cat(tuples, live, pages=100, cur_pages=200, stat_columns=1):
    t = SimpleNamespace(name="snap", schema="app", pages=pages, cur_pages=cur_pages, tuples=tuples)
    cols = [SimpleNamespace(table="snap", column="c%d" % i) for i in range(stat_columns)]
    fr = SimpleNamespace(table="snap", live_tuples=live, last_analyze="2026-11-03 01:00:00", last_autoanalyze="never")
    return C.Catalog([t], [], cols, [fr])


def test_freshness_names_zero_rows_instead_of_saying_the_table_grew():
    v = _cat(0, 2_000_000).freshness("snap")
    assert not v.fresh and v.reason.startswith("统计行数 0、实际约 2000000 行")
    assert "之后长大了" not in v.reason.replace("不是「之后长大了」", "") and round(v.drift, 2) == 1.0
    empty = _cat(0, 2_000_000, stat_columns=0).freshness("snap")        # 空表 ANALYZE 后 pg_stats 也可能没有行
    assert "从未被" not in empty.reason and empty.reason.startswith("统计行数 0")
    grew = _cat(1_000_000, 1_200_000).freshness("snap")
    assert not grew.fresh and "之后长大了" in grew.reason             # 只是页数偏离:原说法不变


def test_freshness_table_has_reltuples_and_a_note():
    ev = SimpleNamespace(
        tables=[SimpleNamespace(name="snap", tuples=0)],
        freshness=[E.StatsFreshness("app", "snap", 2_000_000, 0, "2026-11-03 01:00:00", "never", 3, 0)])
    out = E._freshness_section(ev)
    assert "| SCHEMA | TABLE | RELTUPLES | LIVE_TUP |" in out and "| app | snap | 0 | 2000000 |" in out
    assert "> app.snap:统计行数 0、实际约 2000000 行" in out


def test_ledger_stale_line_uses_the_shared_judgement():
    ev = SimpleNamespace(plan="", tables=[SimpleNamespace(name="snap", tuples=0)],
                         freshness=[SimpleNamespace(table="snap", live_tuples=2_000_000, last_analyze="x")])
    assert "ANALYZE 时数据尚未可见,不是之后长大了" in LF._stale_line(ev, "app.snap")
    ev2 = SimpleNamespace(plan="", tables=[SimpleNamespace(name="snap", tuples=1000)],
                          freshness=[SimpleNamespace(table="snap", live_tuples=2_000_000, last_analyze="x")])
    assert "统计行数远少于实际" in LF._stale_line(ev2, "app.snap")


# --- 对比窗口按快照时刻 ------------------------------------------------------------

def test_windows_start_at_the_onset_snapshot_not_the_whole_hour():
    pts = [T.HourPoint("2026-11-02 %02d:00" % h, 100, 100 * ms, since="2026-11-02 %02d:53" % (h - 1),
                       until="2026-11-02 %02d:53" % h) for h, ms in zip(range(1, 9), [6, 6, 6, 6, 60, 60, 60, 60])]
    r = T.TrendReport(points=tuple(pts), shift=T.find_shift(pts))
    assert r.shift and r.shift.hour == "2026-11-02 05:00"
    assert H._windows(r) == ["2026-11-02 02:53", "2026-11-02 04:53", "2026-11-02 06:53"]
    bare = T.TrendReport(points=tuple(T.HourPoint(p.hour, p.calls, p.total_ms) for p in pts), shift=r.shift)
    assert H._windows(bare)[1] == T.onset_floor(bare) == "2026-11-02 04:00"     # 没记快照时刻:退回 onset_floor 整点


def test_explain_runsession_reexports_the_shared_clock():
    sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-explain" / "scripts"))
    import runsession
    assert runsession.elapsed_seconds is runclock.elapsed_seconds and runsession.CLOCK_SCRIPT == runclock.CLOCK_SCRIPT
    assert runclock.span_text(3725) == "1 小时 2 分 5 秒"
