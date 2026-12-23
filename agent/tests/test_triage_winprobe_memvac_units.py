"""首诊窗口模式自取数(common/triage/winprobe.py,1.6.1)。

机制:所问时段过去之后,首诊原来只看累计榜和覆盖说明,判「缺证」就收口;台账里没有任何那段时间的实测,
潜在根因无从引用。这里核对:gs_asp 分钟级活跃会话对之前同长一段(峰值分钟、头号应用、倍数、是否激增);
timewin.cover 选包住时段的快照对,与之前同样长的一对比较回滚增量(快照间隔明说);内存类问题读动态内存峰值
(明说没有时间);取不到就不入账。应用名、快照号都是虚构的,全部不连库。
"""
import datetime as dt
import pathlib
import sys

_AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_AGENT))

from common.grmp.errors import QueryError  # noqa: E402
from common.triage import winprobe  # noqa: E402

B, E = dt.datetime(2026, 3, 1, 9, 0), dt.datetime(2026, 3, 1, 9, 10)


class _Runner:
    def __init__(self, data, fail=()):
        self.data, self.fail, self.calls = data, set(fail), []

    def run(self, script, values=None):
        self.calls.append((script, dict(values or {})))
        if script in self.fail:
            raise QueryError("模拟失败")
        rows = self.data.get(script, [])
        return rows(values) if callable(rows) else rows


def _asp(cur, base):
    def rows(values):
        src = cur if values["begin_time"] >= B.strftime("%Y-%m-%d %H:%M:%S") else base
        return [{"minute_ts": m + ":00", "app_name": app, "avg_active": v}
                for m, apps in src.items() for app, v in apps.items()]
    return rows


_FLAT = {"2026-03-01 08:%02d" % m: {"app-a": 10.0, "app-b": 8.0} for m in range(50, 60)}
_STORM = {**{"2026-03-01 09:%02d" % m: {"app-a": 10.0, "app-b": 8.0} for m in range(0, 10)},
          "2026-03-01 09:04": {"app-a": 300.0, "app-b": 9.0}}


def test_active_surge_names_the_peak_minute_and_top_app():
    r = _Runner({winprobe.ASP_SCRIPT: _asp(_STORM, _FLAT)})
    fact, = winprobe.active(r, B, E)
    assert fact.metric == winprobe.METRIC_ACTIVE_SURGE and fact.objects == ("app-a",)
    assert fact.value == 309.0 and fact.baseline == 18.0
    assert "09:04" in fact.summary and "app-a 300.0" in fact.summary and "17.2 倍" in fact.summary
    assert "分钟级" in fact.summary and "空闲连接不采样" in fact.summary
    (_, cur), (_, base) = r.calls
    assert (cur["begin_time"], cur["end_time"]) == ("2026-03-01 09:00:00", "2026-03-01 09:10:00")
    assert (base["begin_time"], base["end_time"]) == ("2026-03-01 08:50:00", "2026-03-01 09:00:00")


def test_active_without_surge_is_recorded_as_a_plain_peak():
    r = _Runner({winprobe.ASP_SCRIPT: _asp({k.replace("08:5", "09:0"): v for k, v in _FLAT.items()}, _FLAT)})
    fact, = winprobe.active(r, B, E)
    assert fact.metric == winprobe.METRIC_ACTIVE_PEAK and "倍" in fact.summary


def test_active_without_samples_or_on_failure_records_nothing():
    assert winprobe.active(_Runner({winprobe.ASP_SCRIPT: []}), B, E) == ()
    assert winprobe.active(_Runner({}, fail={winprobe.ASP_SCRIPT}), B, E) == ()


def _snaps(*pairs):
    return [{"snapshot_id": sid, "start_ts": ts} for sid, ts in pairs]


_CLOCK = [{"item": "now", "value": "2026-03-01 10:30:00"}, {"item": "postmaster_start", "value": "2026-02-20 00:00:00"}]
_POINTS = _snaps((101, "2026-03-01 07:01:00"), (102, "2026-03-01 08:01:00"), (103, "2026-03-01 09:01:00"),
                 (104, "2026-03-01 10:01:00"))


def _load(rollbacks, commits=(0, 100, 250, 400)):
    return [{"snapshot_id": sid, "xact_rollback": rb, "xact_commit": c}
            for sid, rb, c in zip((101, 102, 103, 104), rollbacks, commits)]


def test_wdr_compares_the_covering_pair_with_the_pair_before():
    asked_b, asked_e = dt.datetime(2026, 3, 1, 9, 10), dt.datetime(2026, 3, 1, 9, 20)
    r = _Runner({"health.live_counters": _CLOCK, "wdr.snapshots": _POINTS,
                 winprobe.LOAD_SCRIPT: _load((10, 50, 220, 2620))})
    fact, = winprobe.wdr(r, asked_b, asked_e)
    assert fact.metric == winprobe.METRIC_ROLLBACK_SURGE and (fact.value, fact.baseline) == (2400, 170)
    assert "快照 103" in fact.summary and "快照 104" in fact.summary and "快照 102" in fact.summary
    assert "快照 快照" not in fact.summary
    assert "约 60 分钟" in fact.summary and "看不出" in fact.summary and "14.1 倍" in fact.summary
    assert (winprobe.LOAD_SCRIPT, {"begin_snap": 102, "end_snap": 104}) in r.calls


def test_wdr_small_rollback_is_not_a_surge():
    asked_b, asked_e = dt.datetime(2026, 3, 1, 9, 10), dt.datetime(2026, 3, 1, 9, 20)
    r = _Runner({"health.live_counters": _CLOCK, "wdr.snapshots": _POINTS, winprobe.LOAD_SCRIPT: _load((1, 2, 3, 40))})
    fact, = winprobe.wdr(r, asked_b, asked_e)
    assert fact.metric == winprobe.METRIC_ROLLBACK


def test_wdr_records_nothing_when_no_snapshot_pair_covers_the_window():
    late_b, late_e = dt.datetime(2026, 3, 1, 10, 10), dt.datetime(2026, 3, 1, 10, 20)   # 之后还没有快照
    r = _Runner({"health.live_counters": _CLOCK, "wdr.snapshots": _POINTS, winprobe.LOAD_SCRIPT: _load((1, 2, 3, 4))})
    assert winprobe.wdr(r, late_b, late_e) == ()
    assert winprobe.wdr(_Runner({"wdr.snapshots": _POINTS}), B, E) == ()                 # 取不到数据库时钟
    assert winprobe.wdr(_Runner({"health.live_counters": _CLOCK}), B, E) == ()          # 没有快照


def test_wdr_counter_reset_inside_the_pair_records_nothing():
    asked_b, asked_e = dt.datetime(2026, 3, 1, 9, 10), dt.datetime(2026, 3, 1, 9, 20)
    r = _Runner({"health.live_counters": _CLOCK, "wdr.snapshots": _POINTS, winprobe.LOAD_SCRIPT: _load((1, 2, 300, 4))})
    assert winprobe.wdr(r, asked_b, asked_e) == ()


def test_peak_memory_says_it_has_no_time():
    rows = [{"memorytype": "max_dynamic_memory", "memorymbytes": "32000"},
            {"memorytype": "dynamic_peak_memory", "memorymbytes": "31990"}]
    fact, = winprobe.peak_memory(_Runner({winprobe.MEM_SCRIPT: rows}))
    assert fact.metric == winprobe.METRIC_PEAK_NEAR and fact.value == 100.0 and fact.category == "memory"
    assert "没有时间" in fact.summary and "实例启动以来" in fact.summary
    low = [{"memorytype": "max_dynamic_memory", "memorymbytes": "32000"},
           {"memorytype": "dynamic_peak_memory", "memorymbytes": "8000"}]
    assert winprobe.peak_memory(_Runner({winprobe.MEM_SCRIPT: low}))[0].metric == winprobe.METRIC_PEAK
    assert winprobe.peak_memory(_Runner({}, fail={winprobe.MEM_SCRIPT})) == ()


def test_tasks_only_for_a_valid_window_and_memory_only_when_asked():
    r = _Runner({})
    assert set(winprobe.tasks(r, "2026-03-01 09:00", "2026-03-01 09:10", memory=False)) == {
        winprobe.TASK_ACTIVE, winprobe.TASK_WDR}
    assert winprobe.TASK_MEMORY in winprobe.tasks(r, "2026-03-01 09:00:00", "2026-03-01 09:10:00", memory=True)
    assert winprobe.tasks(r, "2026-03-01 09:10", "2026-03-01 09:00", memory=True) == {}
    assert winprobe.tasks(r, "", "", memory=True) == {}
    assert r.calls == []


def test_facts_of_keeps_a_fixed_order_and_ignores_failed_tasks():
    a = winprobe.Fact(winprobe.TASK_ACTIVE, "a", winprobe.METRIC_ACTIVE_PEAK)
    w = winprobe.Fact(winprobe.TASK_WDR, "w", winprobe.METRIC_ROLLBACK)
    raw = {winprobe.TASK_WDR: (w,), winprobe.TASK_ACTIVE: (a,), winprobe.TASK_MEMORY: TimeoutError("x")}
    assert winprobe.facts_of(raw) == (a, w)


def test_memory_question_is_generic():
    assert winprobe.memory_question("报了 memory is temporarily unavailable")
    assert winprobe.memory_question("内存冲高") and winprobe.memory_question("OOM 了")
    assert not winprobe.memory_question("查询变慢")


def test_historical_long_transaction_evidence_includes_actual_window_and_db():
    from types import SimpleNamespace
    r = _Runner({"health.hist_long_xact": [{"database_found": "1", "sample_points": "8", "covered_minutes": "1",
                                           "matched": "0", "first_sample": str(B), "last_sample": str(B)}]})
    r.client = SimpleNamespace(target_db="biz")
    probes = winprobe.tasks(r, str(B), str(E), memory=False, query="昨天有没有超过 10 分钟的长事务")
    facts = winprobe.facts_of({"health.hist_long_xact": probes["health.hist_long_xact"]()})
    assert len(facts) == 1 and "未覆盖" in facts[0].summary and "不能排除" in facts[0].summary
    assert r.calls[0][1]["threshold_s"] == 600 and r.calls[0][1]["datname"] == "biz"


def test_historical_transactions_never_treat_missing_as_clean():
    for rows in ([], [{"database_found": "0"}], [{"database_found": "1", "sample_points": "0"}]):
        r = _Runner({"health.hist_long_xact": rows})
        task = winprobe.tasks(r, str(B), str(E), memory=False, query="昨日的长事务")
        fact, = task["health.hist_long_xact"]()
        assert fact.value is None and "无法判断" in fact.summary


def _legacy_samples(tmp_path, monkeypatch, segments, databases=None):
    from types import SimpleNamespace
    from common.grmp import stale
    from common.grmp.client import GrmpClient

    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_WL_MODE", "run")
    monkeypatch.setenv("GSDB_WL_BUDGET", "3,4,2")
    client = GrmpClient(base_url="http://x", token="t", data_ip="10.0.0.1", path_prefix="/p", target_db="biz")
    client._apply_operations([
        {"id": "1", "cmd_name": "adhoc.database", "cmd_type": "SQL", "param": []},
        {"id": "2", "cmd_name": "adhoc.asp_window", "cmd_type": "SQL",
         "param": [{"param_name": n} for n in ("begin_time", "end_time", "limit")]}])
    calls = []

    def response(op_id, values):
        calls.append((op_id, values))
        if op_id == "1":
            return [{"datid": "32", "datname": "biz"}] if databases is None else databases
        return segments.pop(0)

    def missing(script, params):
        raise stale.StaleScriptError(stale.missing_finding(script))

    client.invoke_id = response
    return SimpleNamespace(client=client, run=missing), calls


def test_legacy_segments_scope_half_open_dedup_and_budget(tmp_path, monkeypatch):
    from common.triage import hist_xact
    row = dict(cn_id="1", sessionid="11", start_time="2026-03-01 07:00:00", xact_start_time="2026-03-01 08:00:00",
               client_port="5432", sample_time="2026-03-01 10:59:00", databaseid="32")
    second = dict(row, sample_time="2026-03-01 11:01:00")
    runner, calls = _legacy_samples(tmp_path, monkeypatch, [
        [row, dict(row, sessionid="99", databaseid="999"), dict(row, sessionid="12", client_port=None),
         dict(row, sessionid="13", sample_time="2026-03-01 11:00:00")], [second], []])
    result = hist_xact.collect(runner, B, B + dt.timedelta(days=1), 300, 3)
    assert result.count == 1 and result.details[0][1] == "11" and result.details[0][-1] == "10860"
    assert len(calls) == 4 and [c[0] for c in calls] == ["1", "2", "2", "2"]
    assert calls[1][1]["end_time"] == calls[2][1]["begin_time"] == "2026-03-01 11:00:00"
    assert "局部" in result.summary and "不能" in result.summary and "adhoc.asp_window" in result.summary


def test_legacy_no_hit_capped_or_no_target_is_unknown(tmp_path, monkeypatch):
    from common.triage import hist_xact
    runner, calls = _legacy_samples(tmp_path, monkeypatch, [[{"sample_time": "2026-03-01 09:01:00"}] * 1000])
    result = hist_xact.collect(runner, B, E, 300, 3)
    assert result.count is None and "截断" in result.summary and len(calls) == 2
    runner, calls = _legacy_samples(tmp_path, monkeypatch, [], databases=[])
    assert hist_xact.collect(runner, B, E, 300, 3).count is None and len(calls) == 1
    monkeypatch.setenv("GSDB_WL_MODE", "off")
    calls.clear()
    assert hist_xact.collect(runner, B, E, 300, 3).count is None and not calls


def test_primary_registration_checked_even_on_plain_triage_runner(tmp_path, monkeypatch):
    from common.triage import hist_xact
    runner, calls = _legacy_samples(tmp_path, monkeypatch, [[]])
    def raw_call(script, params):
        raise AssertionError("未登记的主脚本不应发往中间件")
    runner.run = raw_call
    result = hist_xact.collect(runner, B, E, 300, 3)
    assert result.count is None and "局部未确认" in result.summary and len(calls) == 2


def test_hist_summary_reuse_requires_same_turn_database_and_threshold(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from common import session
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_EVIDENCE_TURN", "turnA")
    monkeypatch.setattr(session, "selected", lambda: "sessionX")
    r = _Runner({"health.hist_long_xact": [{"database_found": 1, "sample_points": 20, "covered_minutes": 10,
                                           "matched": 0, "first_sample": str(B), "last_sample": str(E)}]})
    r.client = SimpleNamespace(target_db="biz", data_ip="10.0.0.1")
    get = lambda: winprobe.hist_xact.collect(r, B, E, 600, 10)
    assert "复用" not in get().summary
    assert "复用" in get().summary and len(r.calls) == 1
    winprobe.hist_xact.collect(r, B, E, 300, 10)
    r.client.target_db = "other"
    assert "复用" not in get().summary
    monkeypatch.setenv("GSDB_EVIDENCE_TURN", "turnB")
    assert "复用" not in get().summary and len(r.calls) == 4


def test_segment_summary_retained_after_ledger_is_created(tmp_path, monkeypatch):
    from common import session
    from common.wl import budget
    monkeypatch.setattr(session, "selected", lambda: "q-session")
    monkeypatch.setenv("GSDB_EVIDENCE_TURN", "q1")
    runner, calls = _legacy_samples(tmp_path, monkeypatch, [[], [{"sample_time": "2026-03-01 11:17:00"}], []])
    get = lambda: winprobe.hist_xact.collect(runner, B, B + dt.timedelta(days=1), 600, 10)
    initial = get()
    assert initial.count is None and "11:17" in initial.summary
    monkeypatch.setattr(budget, "current_ledger", lambda *a: "/tmp/new.json")
    again = get()
    assert again.count is None and "11:17" in again.summary and "复用" in again.summary
    assert len(calls) == 4
    monkeypatch.setenv("GSDB_WL_MODE", "off")
    assert "11:17" not in get().summary and len(calls) == 4


def test_only_implicit_whole_day_repairs_inclusive_end():
    from common.triage import hist_xact
    span = ("2026-02-28 00:00:00", "2026-02-28 23:59:59")
    normalize = hist_xact.normalize_day
    assert normalize("昨天超过10分钟的长事务", *span, B) == (span[0], "2026-03-01 00:00:00")
    for text in ("昨天 00:00:00 到 23:59:59 的长事务", "昨天下午长事务", "昨天同期的长事务", "昨天的慢 SQL"):
        assert normalize(text, *span, B) == span
    assert normalize("昨天的长事务", *span, E + dt.timedelta(days=2)) == span


def test_legacy_reports_unrequested_tail_separately_from_truncated_samples(tmp_path, monkeypatch):
    from common.triage import hist_xact
    runner, _ = _legacy_samples(tmp_path, monkeypatch, [[{"sample_time": "2026-03-01 09:01:00"}] * 1000, [], []])
    result = hist_xact.collect(runner, B, B + dt.timedelta(days=1), 300, 3)
    assert "库号 32" in result.summary and "截断" in result.summary
    assert "未请求" in result.summary and "2026-03-01 15:00:00" in result.summary


def test_history_supplies_separate_review_windows_and_distinguishes_inclusive_threshold():
    summary = dict(database_found=1, sample_points=10, covered_minutes=8, matched=2,
                   first_sample="2026-03-01 00:00:00", last_sample="2026-03-01 15:15:00")
    r = _Runner({"health.hist_long_xact": [
        dict(summary, node_id=1, session_id=9, started="2026-02-28 23:55:00",
             last_seen="2026-03-01 00:05:00", age_seconds=600),
        dict(summary, node_id=1, session_id=8, started="2026-03-01 15:10:00",
             last_seen="2026-03-01 15:15:00", age_seconds=300)]})
    task = winprobe.tasks(r, summary["first_sample"], "2026-03-02 00:00:00", memory=False,
                          query="昨天有没有超过 5 分钟的事务")
    fact, = task["health.hist_long_xact"]()
    assert fact.value == 2 and len(r.calls) == 1
    assert "达到或超过 300 秒" in fact.summary and "严格超过 300 秒的有 1 笔" in fact.summary
    assert "23:55:00" in fact.summary and "00:05:00" in fact.summary
    assert "15:10:00" in fact.summary and "15:15:00" in fact.summary and "至少 300 秒" in fact.summary
