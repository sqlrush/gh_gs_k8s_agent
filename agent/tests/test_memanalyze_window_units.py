"""memanalyze history 的时段回看(1.6.1,2026-12-08)。

机制:用户只说「大约多久之前报了内存不足」时,history 原来只列近一天按内存排的语句 —— 一阵「很多小内存会话」组成的冲高
在单条语句排行里不冒头,近一天别的时刻的大内存语句反倒被当成方向;L1 整层标「回看不了」,dynamic_peak_memory 也不提。
这里核对:--from/--to/--around 的时段解析;时段内的活跃会话(gs_asp 落表样本)对之前同长时段;现有连接里在时段内
建立的(sessid 前段 = 线程启动时间);时段内语句的内存(近一天按内存排行里按时段筛,采满上限时如实写出上界);
时段外的大内存语句降为关注;以及 history 读 L1 峰值并说明它没有时间。全部不连库,应用名、SQL 号都是虚构的。
"""
import datetime as dt
import importlib.util
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-memanalyze" / "scripts"

_MODS = ("model", "thresholds", "util", "probe", "capability", "collectors", "wlm", "trend", "report", "render",
         "oplayer", "opclass", "opinfer", "opsnap", "histwin", "histconn", "histsql", "memanalyze")
for _m in _MODS:
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))


def _load(mod: str):
    spec = importlib.util.spec_from_file_location(mod, _SCRIPTS / f"{mod}.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules[mod] = m
    spec.loader.exec_module(m)
    return m


model = _load("model")
thresholds = _load("thresholds")
histwin = _load("histwin")
histconn = _load("histconn")
histsql = _load("histsql")
memanalyze = _load("memanalyze")

from common import access, windata  # noqa: E402

TH = thresholds.default_thresholds()
NOW = dt.datetime(2026, 12, 9, 9, 20, 0)
CST = dt.timedelta(hours=8)


def _ts(text: str) -> dt.datetime:
    return dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S")


def _s(v):
    return "" if v is None else str(v)


class _Runner:
    """按脚本名分发;值是函数(收到参数,回行)或现成的行。行一律渲染成字符串(协议形态)。"""

    def __init__(self, routes=None, fail=()):
        self.routes = routes or {}
        self.fail = fail
        self.calls = []

    def run(self, script, values=None):
        self.calls.append((script, dict(values or {})))
        if script in self.fail:
            raise access.QueryError("permission denied for relation behind %s" % script)
        route = self.routes.get(script, [])
        rows = route(dict(values or {})) if callable(route) else route
        return [{k: _s(v) for k, v in r.items()} for r in rows]


# ---------------------------------------------------------------- 时段解析

def test_from_to_absolute_and_relative():
    sp = histwin.resolve(histwin.Request(from_text="2026-12-09 07:57", to_text="2026-12-09 08:07"), NOW)
    assert (sp.begin, sp.end) == (_ts("2026-12-09 07:57:00"), _ts("2026-12-09 08:07:00"))
    sp = histwin.resolve(histwin.Request(from_text="85m-ago", to_text="70m-ago"), NOW)
    assert (sp.begin, sp.end) == (_ts("2026-12-09 07:55:00"), _ts("2026-12-09 08:10:00"))


def test_around_centers_the_span_and_defaults_to_ten_minutes():
    sp = histwin.resolve(histwin.Request(around="2026-12-09 08:02"), NOW)
    assert (sp.begin, sp.end) == (_ts("2026-12-09 07:57:00"), _ts("2026-12-09 08:07:00"))
    sp = histwin.resolve(histwin.Request(around="75m-ago", span="4m"), NOW)
    assert (sp.begin, sp.end) == (_ts("2026-12-09 08:03:00"), _ts("2026-12-09 08:07:00"))


@pytest.mark.parametrize("req", [
    histwin.Request(around="2026-12-09 08:02", from_text="2026-12-09 07:00"),   # 两种写法只能二选一
    histwin.Request(span="10m"),                                                 # --span 只配 --around
    histwin.Request(to_text="2026-12-09 08:00"),                                 # 只给终点
    histwin.Request(around="明天"),
])
def test_bad_requests_say_why(req):
    with pytest.raises(ValueError):
        histwin.resolve(req, NOW)


def test_baseline_is_the_same_length_right_before():
    sp = histwin.resolve(histwin.Request(from_text="2026-12-09 07:57", to_text="2026-12-09 08:07"), NOW)
    base = histwin.baseline(sp)
    assert (base.begin, base.end) == (_ts("2026-12-09 07:47:00"), _ts("2026-12-09 07:57:00"))


def test_empty_request_means_no_window():
    assert histwin.Request().empty and not histwin.Request(around="10m-ago").empty


# ---------------------------------------------------------------- 时段内的活跃会话(gs_asp 落表样本)

def _asp(per_minute):
    def route(params):
        lo, hi = _ts(params["begin_time"]), _ts(params["end_time"])
        rows = []
        for minute, apps in per_minute.items():
            if lo <= _ts(minute) <= hi:
                for app, avg in apps.items():
                    rows.append({"minute_ts": minute, "app_name": app, "sample_rows": int(avg * 12),
                                 "sample_points": 12, "avg_active": avg})
        return rows
    return route


_STORM = {
    **{"2026-12-09 07:%02d:00" % m: {"app-a": 14.0, "app-b": 11.0} for m in range(47, 60)},
    "2026-12-09 08:00:00": {"app-a": 14.9, "app-b": 12.1},
    "2026-12-09 08:02:00": {"app-a": 14.6, "app-b": 10.5},
    "2026-12-09 08:04:00": {"app-a": 473.33, "app-b": 9.25, "app-c": 4.58},
    "2026-12-09 08:06:00": {"app-a": 30.17, "app-b": 9.0},
}
_SPAN = histwin.Span(_ts("2026-12-09 07:57:00"), _ts("2026-12-09 08:07:00"))


def test_active_layer_finds_the_peak_minute_and_its_app():
    r = _Runner({histwin.ASP_SCRIPT: _asp(_STORM)})
    d = histwin.active_dim(r, _SPAN, TH)
    assert d.available and d.rows
    assert [c[0] for c in r.calls] == [histwin.ASP_SCRIPT, histwin.ASP_SCRIPT]
    assert r.calls[1][1]["begin_time"] == "2026-12-09 07:47:00"        # 之前同长时段当基线
    assert "08:04" in d.headline and "app-a" in d.headline and "487.2" in d.headline
    surge = [f for f in d.findings if f.code == "MEM_WINDOW_ACTIVE_SURGE"]
    assert len(surge) == 1 and "app-a" in surge[0].evidence
    minutes = [row[0] for row in d.rows]
    assert minutes == sorted(minutes)


def test_flat_activity_has_no_surge_finding():
    flat = {k: {"app-a": 14.0, "app-b": 11.0} for k in _STORM}
    d = histwin.active_dim(_Runner({histwin.ASP_SCRIPT: _asp(flat)}), _SPAN, TH)
    assert d.rows and not d.findings


def test_active_layer_degrades_with_the_reason():
    d = histwin.active_dim(_Runner(fail=(histwin.ASP_SCRIPT,)), _SPAN, TH)
    assert not d.available and "permission denied" in d.note


def test_no_samples_in_the_window_is_said_not_hidden():
    d = histwin.active_dim(_Runner({histwin.ASP_SCRIPT: []}), _SPAN, TH)
    assert d.available and not d.rows and "gs_asp" in d.note and "不代表" in d.note


# ---------------------------------------------------------------- 现有连接里在时段内建立的

def _epoch(local: str) -> int:
    return int((_ts(local) - CST).replace(tzinfo=dt.timezone.utc).timestamp())


def test_sessid_prefix_is_thread_start_time():
    sid = "%d.139897861547776" % _epoch("2026-12-09 08:05:09")
    assert histconn.sessid_born(sid, CST) == _ts("2026-12-09 08:05:09")
    assert histconn.sessid_born("139897861547776", CST) is None        # 只有线程号,没有启动时间
    assert histconn.sessid_born("abc.def", CST) is None


def _sessions(n_storm=60):
    rows, act = [], []
    for i in range(n_storm):
        tid = 140000000000000 + i
        rows.append({"sessid": "%d.%d" % (_epoch("2026-12-09 08:02:11") + i % 50, tid),
                     "init_mem": 1, "used_mem": 7, "peak_mem": 15})
        act.append({"sessionid": tid, "pid": tid, "usename": "user_a", "application_name": "app-a",
                    "state": "idle", "query": "SELECT 1"})
    for i in range(20):
        tid = 150000000000000 + i
        rows.append({"sessid": "%d.%d" % (_epoch("2026-11-24 09:00:00") + i, tid),
                     "init_mem": 1, "used_mem": 6, "peak_mem": 15})
        act.append({"sessionid": tid, "pid": tid, "usename": "user_b", "application_name": "app-b",
                    "state": "idle", "query": "SELECT 2"})
    return rows, act


def _catalog():
    v = model.ViewInfo
    return model.Catalog({"session_mem": v("dbe_perf.session_memory", ("sessid",), True),
                          "activity": v("pg_stat_activity", ("sessionid",), True)})


def test_connections_born_in_the_window_are_counted_per_app():
    rows, act = _sessions()
    r = _Runner({"memanalyze.session": rows, "memanalyze.activity": act})
    d = histconn.conn_dim(r, _catalog(), _SPAN, CST, TH)
    assert ("memanalyze.session", {"limit": histconn.SCAN_LIMIT}) in r.calls
    by_app = {row[0]: row for row in d.rows}
    assert by_app["app-a"][1] == "60" and by_app["app-a"][2] == "60"
    assert by_app["app-b"][2] == "0"
    burst = [f for f in d.findings if f.code == "MEM_CONN_BURST"]
    assert len(burst) == 1 and "app-a" in burst[0].evidence and "60" in burst[0].evidence
    assert "线程启动时间" in d.note


def test_few_new_connections_are_not_a_burst():
    rows, act = _sessions(n_storm=5)
    d = histconn.conn_dim(_Runner({"memanalyze.session": rows, "memanalyze.activity": act}), _catalog(), _SPAN, CST, TH)
    assert d.rows and not d.findings


def test_full_scan_says_the_count_may_be_short(monkeypatch):
    monkeypatch.setattr(histconn, "SCAN_LIMIT", 10)
    rows, act = _sessions()
    d = histconn.conn_dim(_Runner({"memanalyze.session": rows[:10], "memanalyze.activity": act}),
                          _catalog(), _SPAN, CST, TH)
    assert "上限" in d.note


def test_no_clock_means_no_conversion():
    rows, act = _sessions()
    d = histconn.conn_dim(_Runner({"memanalyze.session": rows, "memanalyze.activity": act}), _catalog(), _SPAN, None, TH)
    assert not d.available and "时钟" in d.note


# ---------------------------------------------------------------- 时段内语句的内存

def _hist(rows_spec):
    return [{"queryid": q, "user_name": "user_a", "start_time": t, "duration_ms": ms, "used_memory": mb,
             "query": "SELECT %s FROM acct.t_acct_bal WHERE acct_no = $1" % q} for q, t, ms, mb in rows_spec]


def test_window_sql_keeps_only_statements_started_in_the_window():
    rows = _hist([(9000000001, "2026-12-08 21:44:20", 246001, 1187),
                  (1111, "2026-12-09 08:04:12", 1800, 3), (2222, "2026-12-09 08:05:40", 2400, 2),
                  (3333, "2026-12-08 09:25:43", 1389, 3)])
    r = _Runner({histsql.HIST_SCRIPT: rows})
    d = histsql.sql_dim(r, _SPAN, NOW, TH, 20)
    assert r.calls == [(histsql.HIST_SCRIPT, {"limit": histsql.SCAN_LIMIT})]
    assert [row[0] for row in d.rows] == ["1111", "2222"]
    assert not d.findings and "没有" in d.note and "大内存" in d.note
    assert "08:04" in d.headline


def test_window_sql_full_scan_states_the_upper_bound(monkeypatch):
    monkeypatch.setattr(histsql, "SCAN_LIMIT", 3)
    rows = _hist([(9, "2026-12-08 21:44:20", 246001, 1187), (1111, "2026-12-09 08:04:12", 1800, 3),
                  (4444, "2026-12-08 10:00:00", 1000, 3)])
    d = histsql.sql_dim(_Runner({histsql.HIST_SCRIPT: rows}), _SPAN, NOW, TH, 20)
    assert "3 MB" in d.note and "不超过" in d.note and "按上限" in d.note


def test_window_sql_older_than_a_day_says_it_is_not_covered():
    """所问时段整段早于一天前:不取数(脚本只覆盖近一天),输出里写明取不到。"""
    old = histwin.Span(_ts("2026-12-08 07:00:00"), _ts("2026-12-08 07:10:00"))
    r = _Runner({histsql.HIST_SCRIPT: []})
    d = histsql.sql_dim(r, old, NOW, TH, 20)
    assert r.calls == [] and not d.available
    assert "早于一天前" in d.note and "取不到" in d.note


def test_window_sql_partly_older_than_a_day_says_which_part_is_not_covered():
    part = histwin.Span(_ts("2026-12-08 09:15:00"), _ts("2026-12-08 09:25:00"))
    rows = _hist([(1111, "2026-12-08 09:22:00", 1800, 3)])
    d = histsql.sql_dim(_Runner({histsql.HIST_SCRIPT: rows}), part, NOW, TH, 20)
    assert d.available and [row[0] for row in d.rows] == ["1111"]
    assert "开头早于一天前" in d.note and "不在这条脚本的覆盖范围" in d.note


def test_window_sql_reports_a_big_statement_in_the_window():
    rows = _hist([(7777, "2026-12-09 08:03:00", 6000, 2048)])
    d = histsql.sql_dim(_Runner({histsql.HIST_SCRIPT: rows}), _SPAN, NOW, TH, 20)
    assert [f.code for f in d.findings] == ["MEM_SQL_HOG"]


def test_day_ranking_hog_outside_the_window_is_demoted():
    """近一天排行(L4)里的大内存语句不在所问时段:降为关注并写明对不上(近一天别的时刻的大内存语句不能当成这次的方向)。"""
    hog = model.Finding(model.DIM_SQL, "MEM_SQL_HOG", model.Severity.WARN, "SQL 内存用量(执行历史)", "1.16 GB",
                        ">=1.00 GB", "query_id 9000000001 执行时用了 1.16 GB(SQL 执行历史),SQL:SELECT …")
    inside = model.Finding(model.DIM_SQL, "MEM_SQL_HOG", model.Severity.WARN, "SQL 内存用量(执行历史)", "2.00 GB",
                           ">=1.00 GB", "query_id 7777 执行时用了 2.00 GB(SQL 执行历史),SQL:SELECT …")
    l4 = model.DimResult(model.DIM_SQL, headers=["query_id", "开始时间", "耗时(ms)", "内存(执行历史)", "SQL"],
                         rows=[["9000000001", "2026-12-08 21:44:20", "246001", "1.16 GB", "SELECT …"],
                               ["7777", "2026-12-09 08:03:00", "6000", "2.00 GB", "SELECT …"]],
                         findings=[hog, inside])
    out = histsql.demote_outside(l4, _SPAN)
    assert out is not l4 and l4.findings[0].severity == model.Severity.WARN          # 不改原对象
    first, second = out.findings
    assert first.severity == model.Severity.NOTICE and "不在所问时段" in first.evidence and "21:44" in first.evidence
    assert second == inside


def test_window_older_than_a_day_is_not_covered():
    old = histwin.Span(_ts("2026-12-07 08:00:00"), _ts("2026-12-07 08:10:00"))
    d = histsql.sql_dim(_Runner({histsql.HIST_SCRIPT: []}), old, NOW, TH, 20)
    assert not d.available and "一天" in d.note


# ---------------------------------------------------------------- history 整体

_MEM = [{"memorytype": k, "memorymbytes": v} for k, v in (
    ("max_dynamic_memory", 32742), ("dynamic_used_memory", 14965), ("dynamic_peak_memory", 32739),
    ("process_used_memory", 31250), ("other_used_memory", 1077))]
_LIVE = [{"item": "now", "value": "2026-12-09 09:20:00"}, {"item": "postmaster_start", "value": "2026-11-23 23:09:21"}]


def _history_runner():
    rows, act = _sessions()
    return _Runner({"memanalyze.instance": _MEM, "health.live_counters": _LIVE, histwin.ASP_SCRIPT: _asp(_STORM),
                    "memanalyze.session": rows, "memanalyze.activity": act,
                    histsql.HIST_SCRIPT: _hist([(1111, "2026-12-09 08:04:12", 1800, 3)])})


@pytest.fixture
def probed(monkeypatch):
    cat = model.Catalog({"instance": model.ViewInfo("gs_total_memory_detail", ("memorytype",), True),
                         "session_mem": model.ViewInfo("dbe_perf.session_memory", ("sessid",), True),
                         "activity": model.ViewInfo("pg_stat_activity", ("sessionid",), True)})
    monkeypatch.setattr(memanalyze, "_setup", lambda runner: (cat, model.Capability()))
    monkeypatch.setattr(windata, "utc_now", lambda: NOW - CST)
    return cat


def test_history_reads_the_peak_and_says_it_has_no_time(probed):
    ev = memanalyze.run_history(_history_runner(), "c", 20)
    l1 = next(d for d in ev.dims if d.dimension == model.DIM_INSTANCE)
    assert l1.available and "没有时间" in l1.note
    assert any(f.code == "MEM_PEAK_FALLBACK" for f in ev.findings)
    assert any("--from" in n for n in ev.notes)                         # 指路:要回看某段时间加时段参数


def test_history_window_adds_the_three_window_layers_and_guidance(probed):
    ev = memanalyze.run_history(_history_runner(), "c", 20, histwin.Request(around="2026-12-09 08:02"))
    names = [d.dimension for d in ev.dims]
    for dim in (histwin.DIM_ACTIVE, histconn.DIM_CONN, histsql.DIM_SQL_WINDOW):
        assert dim in names
    codes = {f.code for f in ev.findings}
    assert {"MEM_WINDOW_ACTIVE_SURGE", "MEM_CONN_BURST"} <= codes
    l4 = next(d for d in ev.dims if d.dimension == model.DIM_SQL)
    assert l4.available and "近一天" in l4.note
    text = " ".join(ev.notes)
    assert "没有时间" in text and "WDR" in text and "回滚" in text and "连接" in text
    assert ev.to_dict()["window"]["begin"] == "2026-12-09 07:57:00"
    md = memanalyze.report.render_markdown(ev)
    assert "## " + histconn.DIM_CONN in md and "app-a" in md


def test_history_window_without_clock_still_runs_absolute_times(probed):
    r = _history_runner()
    r.routes.pop("health.live_counters")
    ev = memanalyze.run_history(r, "c", 20, histwin.Request(from_text="2026-12-09 07:57", to_text="2026-12-09 08:07"))
    conn = next(d for d in ev.dims if d.dimension == histconn.DIM_CONN)
    assert not conn.available and "时钟" in conn.note
    assert any(d.dimension == histwin.DIM_ACTIVE and d.rows for d in ev.dims)


def test_cli_accepts_window_options_on_history_only():
    args = memanalyze._parse_args(["history", "--from", "85m-ago", "--to", "70m-ago"])
    assert (args.from_text, args.to_text) == ("85m-ago", "70m-ago")
    args = memanalyze._parse_args(["history", "--around", "2026-12-09 08:02", "--span", "6m"])
    assert (args.around, args.span) == ("2026-12-09 08:02", "6m")
    with pytest.raises(SystemExit):
        memanalyze._parse_args(["snapshot", "--from", "85m-ago"])
