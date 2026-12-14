"""拐点定位(v1.7.0 巡检,common/inspect/onset.py)。

钉住:
  1. 库内(分钟级活跃会话)与平台(监控曲线)两侧拐点相差在容差内:起点确认,取库内时刻;
  2. 对不上:两个时刻都给,basis 写明各自依据;
  3. 都没有明显发作:found=False,basis 是固定那句「这段时间没有明显发作，按此刻状态 + 累计增量巡检」;
  4. 没有管控会话 / 平台接口没取到:只按库内定,basis 说明平台为什么没有;
  5. 判定规则与首诊补拐点共用 time_model.bucket_onset;累计量(WDR)取增量;
  6. 拐点后涨得最多的等待事件与语句记成事实;时间窗、focus 写错直接报错;
  7. 库内拐点的冲高已经回落、又找得到拐点后涨得最多的语句时,用首诊的 window_sql.check_statement 只核对这一条
     (执行历史一次,成立时再取所读表的统计新鲜度与目录行数各一次):换了计划又单次变慢才记事实(变化槽)、依据末尾接一句短的;
     冲高还在、没换计划、没变慢都不记;执行历史没取到时依据里写明,不抛;
  8. 换计划成立时再按语句号取一次执行用户(sqlfetch.from_statement,已登记):记成「语句 X 的执行用户 Y」(范围槽),依据里
     那条语句后面带上用户;取不到、出错、时限用完都不记、不抛,依据里写明没取到。
"""
from datetime import datetime, timedelta

import pytest

from common.inspect import facts as F
from common.inspect import onset, onset_platform, onset_series
from common.mgmt.result import MgmtResult
from common.triage import time_model

START, END = "2026-12-11 09:00:00", "2026-12-11 09:40:00"
T0 = datetime(2026, 12, 11, 9, 0, 0)
METRICS_API = "api.tpops.monitor.metrics"


def _minutes(n=41):
    return [(T0 + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S") for i in range(n)]


def _asp_rows(jump_at=31, base=1.0, high=15.0):
    rows = []
    for i, m in enumerate(_minutes()):
        rows.append({"minute_ts": m, "wait_event": "none", "sample_rows": "6", "sample_points": "6",
                     "avg_active": str(base)})
        if i >= jump_at:
            rows.append({"minute_ts": m, "wait_event": "transactionid", "sample_rows": "84", "sample_points": "6",
                         "avg_active": str(high - base)})
    return rows


def _sql_rows(jump_at=31):
    rows = []
    for i, m in enumerate(_minutes()):
        rows.append({"minute_ts": m, "sql_id": "11", "sample_rows": "6", "sample_points": "6", "avg_active": "1.0",
                     "query_sample": "SELECT 1"})
        if i >= jump_at:
            rows.append({"minute_ts": m, "sql_id": "4242", "sample_rows": "84", "sample_points": "6",
                         "avg_active": "14.0", "query_sample": "UPDATE acct.t_account SET bal = $1"})
    return rows


class Runner:
    def __init__(self, rows=None, fail=()):
        self.rows, self.fail, self.calls = dict(rows or {}), set(fail), []

    def run(self, name, values=None):
        from common.access import QueryError
        self.calls.append((name, dict(values or {})))
        if name in self.fail:
            raise QueryError("relation does not exist")
        return self.rows.get(name, [])


def _curve(jump_at=31, base=20.0, high=90.0, metric="sys001_cpu_usage", node="dn_6001"):
    rows = []
    for i in range(41):
        t = (T0 + timedelta(minutes=i, seconds=30)).strftime("%Y-%m-%d %H:%M:%S")
        rows.append({"metric": metric, "node_id": node, "node_role": "primary", "interval_s": 60.0,
                     "dimension": None, "time": t, "value": high if i >= jump_at else base})
    return tuple(rows)


@pytest.fixture
def platform(monkeypatch):
    """替换平台曲线的取数:state["res"] 是要回的 MgmtResult,state["asked"] 记下查了哪些指标。"""
    state = {"res": MgmtResult(METRICS_API, "ok", _curve()), "asked": None}

    def fake(_mgmt, start, end, *, metrics=(), **_kw):
        state["asked"] = (start, end, tuple(metrics))
        return state["res"]
    monkeypatch.setattr(onset_platform, "metric_series", fake)
    return state


def _db(**over):
    rows = {onset_series.ASP_WAIT: _asp_rows(), onset_series.ASP_SQL: _sql_rows()}
    rows.update(over)
    return Runner(rows)


def test_both_sides_agree_confirm_the_db_time(platform):
    got = onset.detect_onset(_db(), object(), START, END)
    assert got.found and got.agree is True
    assert got.db_at == "2026-12-11 09:31:00" and got.platform_at == "2026-12-11 09:31:30"
    assert got.shape == "sudden"
    assert "两侧拐点一致" in got.basis and "相差 30 秒" in got.basis
    slots = {(f.source, f.slot) for f in got.facts}
    assert ("sql:" + onset_series.ASP_WAIT, F.SLOT_TIME) in slots and ("api:" + METRICS_API, F.SLOT_TIME) in slots
    assert platform["asked"][:2] == (START, END)
    plat = next(f for f in got.facts if f.source == "api:" + METRICS_API)
    assert "由约 20.0% 升到 90.0%" in plat.summary or "由约 20% 升到 90%" in plat.summary      # 平台读数带单位
    assert "% 升到" in got.basis


def test_sides_disagree_keep_both_times_and_basis(platform):
    platform["res"] = MgmtResult(METRICS_API, "ok", _curve(jump_at=10))
    got = onset.detect_onset(_db(), object(), START, END)
    assert got.found and got.agree is False
    assert (got.db_at, got.platform_at) == ("2026-12-11 09:31:00", "2026-12-11 09:10:30")
    assert "对不上" in got.basis and "09:31:00" in got.basis and "09:10:30" in got.basis


def test_no_onset_anywhere(platform):
    platform["res"] = MgmtResult(METRICS_API, "ok", _curve(jump_at=99))
    got = onset.detect_onset(_db(**{onset_series.ASP_WAIT: _asp_rows(jump_at=99)}), object(), START, END)
    assert not got.found and got.agree is None and got.db_at == got.platform_at == ""
    assert got.basis.startswith(onset.NO_ONSET)
    assert got.facts and got.facts[0].slot == F.SLOT_TIME and "都没有明显发作" in got.facts[0].summary


def test_nothing_collected_is_unknown_without_facts(platform):
    platform["res"] = MgmtResult(METRICS_API, "not_enabled", note="本环境未开通")
    got = onset.detect_onset(Runner(fail={onset_series.ASP_WAIT, onset_series.STMT_HIST}), object(), START, END)
    assert not got.found and got.shape == "unknown" and got.facts == ()
    assert onset_series.ASP_WAIT + " 没取到" in got.basis and "没取到" in got.basis


def test_without_mgmt_only_the_db_side_is_used(platform):
    got = onset.detect_onset(_db(), None, START, END)
    assert got.found and got.agree is None and got.platform_at == ""
    assert "平台侧未开通" in got.basis and platform["asked"] is None


def test_platform_not_enabled_is_said_in_basis(platform):
    platform["res"] = MgmtResult(METRICS_API, "not_enabled", note="本环境未开通")
    got = onset.detect_onset(_db(), object(), START, END)
    assert got.found and got.agree is None
    assert METRICS_API in got.basis and "本环境未开通" in got.basis


def test_platform_only_onset_when_db_is_flat(platform):
    got = onset.detect_onset(_db(**{onset_series.ASP_WAIT: _asp_rows(jump_at=99)}), object(), START, END)
    assert got.found and got.db_at == "" and got.platform_at == "2026-12-11 09:31:30" and got.agree is None
    assert got.basis.startswith("平台拐点")


def test_slow_statement_series_takes_over_when_asp_is_missing(platform):
    stmt = [{"minute_ts": m, "stmt_cnt": "9", "slow_cnt": "40" if i >= 20 else "1", "avg_ms": "10",
             "total_ms": "90", "cpu_ms": "1", "io_ms": "1", "lock_ms": "0"} for i, m in enumerate(_minutes())]
    runner = Runner({onset_series.STMT_HIST: stmt}, fail={onset_series.ASP_WAIT})
    got = onset.detect_onset(runner, None, START, END)
    assert got.found and got.db_at == "2026-12-11 09:20:00"
    assert any(f.source == "sql:" + onset_series.STMT_HIST and f.slot == F.SLOT_TIME for f in got.facts)


def test_small_wobbles_below_the_floor_are_not_onsets(platform):
    flat = _asp_rows(jump_at=31, base=0.2, high=1.5)            # 倍数大,但峰值不到 2 个活跃会话
    got = onset.detect_onset(_db(**{onset_series.ASP_WAIT: flat}), None, START, END)
    assert not got.found


def test_leader_facts_name_the_wait_event_and_statement(platform):
    got = onset.detect_onset(_db(), None, START, END)
    wait = next(f for f in got.facts if f.slot == F.SLOT_PHENOMENON)
    sql = next(f for f in got.facts if f.slot == F.SLOT_SCOPE)
    assert wait.values["wait_event"] == "transactionid" and wait.values["after"] > wait.values["before"]
    assert sql.values["sql_id"] == "4242" and "UPDATE acct.t_account" in sql.summary


def test_series_queries_use_the_window_and_limits():
    runner = _db()
    onset_series.collect(runner, START, END)
    by_name = dict(runner.calls)
    assert by_name[onset_series.ASP_WAIT] == {"begin_time": START, "end_time": END, "limit": onset_series.ROW_LIMIT}
    assert by_name[onset_series.ASP_SQL]["top"] == onset_series.TOP_SQL


def test_onset_rule_is_shared_with_time_model(monkeypatch, platform):
    seen = []

    def spy(points):
        seen.append(len(points))
        return ("steady", "", 1.0)
    monkeypatch.setattr(time_model, "bucket_onset", spy)
    got = onset.detect_onset(_db(), object(), START, END)
    assert seen and not got.found


def test_wdr_counters_are_turned_into_deltas(monkeypatch):
    plan = type("Plan", (), {"has_pair": True, "begin_snap": 1, "end_snap": 5, "note": ""})()
    monkeypatch.setattr(onset_series.winsnap, "resolve", lambda *_a: plan)
    load = [{"snapshot_id": str(i), "start_ts": "s%d" % i, "end_ts": "2026-12-11 09:%02d:00" % (i * 10),
             "db_time": str(v)} for i, v in enumerate([100, 200, 300, 400, 5000000], start=0)]
    got = onset_series.collect(Runner({onset_series.WDR_LOAD: load}), START, END)
    wdr = next(s for s in got.series if s.key == "wdr_db_time")
    assert [v for _, v in wdr.points] == [100.0, 100.0, 100.0, 4999600.0]


def test_wdr_counter_reset_is_not_subtracted(monkeypatch):
    plan = type("Plan", (), {"has_pair": True, "begin_snap": 1, "end_snap": 3, "note": ""})()
    monkeypatch.setattr(onset_series.winsnap, "resolve", lambda *_a: plan)
    load = [{"snapshot_id": str(i), "end_ts": "2026-12-11 09:%02d:00" % (i * 10), "db_time": str(v)}
            for i, v in enumerate([500, 900, 10, 40])]
    got = onset_series.collect(Runner({onset_series.WDR_LOAD: load}), START, END)
    assert not any(s.key == "wdr_db_time" for s in got.series)
    assert any("计数倒退" in n for n in got.notes)


@pytest.mark.parametrize("start, end", [("2026-12-11 09:40:00", START), ("09:00", END), ("", "")])
def test_bad_window_fails_fast(start, end):
    with pytest.raises(ValueError):
        onset.detect_onset(Runner(), None, start, end)


def test_focus_picks_platform_metrics_and_rejects_unknown(platform):
    onset.detect_onset(_db(), object(), START, END, focus=("host_cpu",))
    assert platform["asked"][2][0] == "sys001_cpu_usage"
    assert onset_platform.metrics_for(frozenset({"lock", "io"}))[:3] == ("sys069_iops", "cpu_wait_usage",
                                                                         "rds195_gaussv5_locks_session")
    with pytest.raises(ValueError):
        onset.detect_onset(_db(), object(), START, END, focus=("disk_full_soon",))


def _plat_rows(node, ip, dim, base, values=None):
    values = values or [base + i for i in range(3)]
    return tuple({"metric": "sys001_cpu_usage", "node_id": node, "node_role": "primary" if node else None, "node_ip": ip,
                  "interval_s": 60.0, "dimension": dim, "time": "2026-12-11 09:%02d:00" % i, "value": v}
                 for i, v in enumerate(values))


def test_platform_series_split_by_node_and_key_and_unattributed_points_left_out():
    """适配层按数据 IP 归节点:认出的点 node_id 有值;键对不上 IP、候选节点又不止一个时 node_id 为空,不参与。"""
    res = MgmtResult(METRICS_API, "ok", _plat_rows("dn_6001", "10.0.0.1", None, 10) + _plat_rows("dn_6002", "10.0.0.2", None, 20)
                     + _plat_rows("dn_6001", None, "avg", 30) + _plat_rows(None, None, "10.9.9.2", 40))
    got = {(s.node, s.label, s.points[0][1]) for s in onset_platform.series_of(res)}
    assert got == {("dn_6001", "sys001_cpu_usage", 10.0), ("dn_6002", "sys001_cpu_usage", 20.0),
                   ("dn_6001", "sys001_cpu_usage(avg)", 30.0)}
    assert onset_platform.unavailable_note(res) == ""


def test_platform_points_all_unattributed_or_down_say_so():
    note = "series 的键 10.9.9.2 对不上本实例节点的 IP,这些点没归到节点"
    stray = MgmtResult(METRICS_API, "ok", _plat_rows(None, None, "10.9.9.2", 40), note)
    assert onset_platform.series_of(stray) == ()
    assert "都没归到本实例节点" in onset_platform.unavailable_note(stray) and "10.9.9.2" in onset_platform.unavailable_note(stray)
    down = MgmtResult(METRICS_API, "ok", _plat_rows("dn_6001", "10.0.0.1", None, 0, values=[None, None, None]))
    assert onset_platform.series_of(down) == () and onset_platform.unavailable_note(down)


def test_platform_unrecognised_ips_on_one_node_stay_separate_series():
    res = MgmtResult(METRICS_API, "ok", _plat_rows("dn_6001", "10.9.9.1", None, 10) + _plat_rows("dn_6001", "10.9.9.2", None, 50))
    firsts = sorted(s.points[0][1] for s in onset_platform.series_of(res))
    assert firsts == [10.0, 50.0], "同一节点、不同 IP 的两条不能并成一条"


# ---------------------------------------------------------------- 已结束的冲高:主导语句换计划的核对(window_sql)

from common.triage import window_sql  # noqa: E402

SID = "4242"
NEW_PLAN = "Nested Loop  (cost=0.00..1.00 rows=1 width=8)\n  ->  Index Scan using idx_a on t_account a  (cost=0.00..1.00 rows=1 width=8)"
OLD_PLAN = "Hash Join  (cost=0.00..9.00 rows=900 width=8)\n  ->  Seq Scan on t_account a  (cost=0.00..1.00 rows=900 width=8)"


def _history(new_sig="c8e8", new_ms=900000.0):
    rows = [{"hour": "2026-12-%02d 09:00" % d, "runs": "40", "avg_ms": "150000.0", "max_ms": "160000.0",
             "plan_sig": "07bf", "query_plan": OLD_PLAN if d == 5 else ""} for d in range(5, 11)]
    return rows + [{"hour": "2026-12-11 09:00", "runs": "40", "avg_ms": str(new_ms), "max_ms": str(new_ms),
                    "plan_sig": new_sig, "query_plan": NEW_PLAN}]


FRESH = [{"schemaname": "acct", "relname": "t_account", "n_live_tup": "329000000", "last_analyze": "never",
          "last_autoanalyze": "2026-12-10 08:00:00"}]
TABLES = [{"nspname": "acct", "relname": "t_account", "reltuples": "300000000"}]
USER = [{"query": "UPDATE acct.t_account SET bal = $1", "user_name": "rpt_user"}]


def _ended(**over):
    """09:31 起冲高、09:38 起回落到基线:已结束的冲高。"""
    rows = {onset_series.ASP_WAIT: _asp_rows_ended(), onset_series.ASP_SQL: _sql_rows_ended(),
            window_sql.HISTORY_SCRIPT: _history(), window_sql.FRESH_SCRIPT: FRESH, window_sql.TABLES_SCRIPT: TABLES,
            window_sql.USER_SCRIPT: USER}
    rows.update(over)
    return Runner(rows)


def _asp_rows_ended():
    return [r for r in _asp_rows() if not (r["wait_event"] == "transactionid" and r["minute_ts"] >= "2026-12-11 09:38")]


def _sql_rows_ended():
    return [r for r in _sql_rows() if not (r["sql_id"] == SID and r["minute_ts"] >= "2026-12-11 09:38")]


def _names(runner):
    return [n for n, _ in runner.calls]


def test_an_ended_spike_checks_its_leading_statement_once(platform):
    runner = _ended()
    got = onset.detect_onset(runner, object(), START, END)
    assert got.found and got.db_at == "2026-12-11 09:31:00"
    assert [v for n, v in runner.calls if n == window_sql.HISTORY_SCRIPT] == [{"sid": int(SID), "days": window_sql.HISTORY_DAYS}]
    assert _names(runner).count(window_sql.FRESH_SCRIPT) == 1 and _names(runner).count(window_sql.TABLES_SCRIPT) == 1
    shift = next(f for f in got.facts if f.source == "sql:" + window_sql.HISTORY_SCRIPT)
    assert shift.slot == F.SLOT_CHANGE and shift.values["sql_id"] == SID
    assert shift.values["objects"] == [SID, "acct.t_account"]                  # 记进台账的对象:提交块据此预填潜在根因
    assert "执行计划变了" in shift.summary and "6.0 倍" in shift.summary
    stats = next(f for f in got.facts if f.source == "sql:" + window_sql.FRESH_SCRIPT)
    assert stats.slot == F.SLOT_CHANGE and stats.values["table"] == "acct.t_account"
    assert stats.values["objects"] == ["acct.t_account"] and stats.values["stale"] is True   # 收集早于换计划、行数少于实时
    assert "最近一次收集统计 2026-12-10 08:00:00" in stats.summary
    assert [v for n, v in runner.calls if n == window_sql.USER_SCRIPT] == [{"sid": int(SID)}]   # 只多这一次取数
    user = next(f for f in got.facts if f.source == window_sql.USER_SOURCE)
    assert user.slot == F.SLOT_SCOPE and user.summary == "语句 %s 的执行用户 rpt_user" % SID
    assert user.values["objects"] == [SID, "rpt_user"] and user.values["sql_id"] == SID
    assert got.basis.endswith("；拐点后涨得最多的语句 %s（执行用户 rpt_user）换了执行计划，单次平均为此前的 6.0 倍"
                              "（执行历史与所读表的统计见台账）" % SID)        # 回执「推断起点」那一行看得到,只接一句


def test_a_spike_still_going_does_not_check(platform):
    runner = _db(**{window_sql.HISTORY_SCRIPT: _history()})
    got = onset.detect_onset(runner, object(), START, END)
    assert got.found and window_sql.HISTORY_SCRIPT not in _names(runner)
    assert not any(f.source == "sql:" + window_sql.HISTORY_SCRIPT for f in got.facts)


@pytest.mark.parametrize("history", [_history(new_sig="07bf"), _history(new_ms=200000.0)])
def test_no_plan_change_or_no_slowdown_adds_nothing(platform, history):
    runner = _ended(**{window_sql.HISTORY_SCRIPT: history})
    got = onset.detect_onset(runner, object(), START, END)
    assert not any(f.source.startswith("sql:sqltune") for f in got.facts) and "换了执行计划" not in got.basis
    assert window_sql.FRESH_SCRIPT not in _names(runner) and window_sql.USER_SCRIPT not in _names(runner)


def test_a_failed_history_lookup_is_noted_not_raised(platform):
    runner = Runner({onset_series.ASP_WAIT: _asp_rows_ended(), onset_series.ASP_SQL: _sql_rows_ended()},
                    fail={window_sql.HISTORY_SCRIPT})
    got = onset.detect_onset(runner, object(), START, END)
    assert got.found and not any(f.source.startswith("sql:sqltune") for f in got.facts)
    assert window_sql.HISTORY_SCRIPT in got.basis and window_sql.USER_SCRIPT not in _names(runner)


def test_without_table_stats_the_basis_only_names_the_history(platform):
    """不给库名(按 postgres 登录)时业务表的统计取不到:依据只说执行历史见台账,不提表统计。"""
    runner = _ended(**{window_sql.FRESH_SCRIPT: [], window_sql.TABLES_SCRIPT: []})
    got = onset.detect_onset(runner, object(), START, END)
    assert got.basis.endswith("（执行历史见台账）")
    assert not any(f.source == "sql:" + window_sql.FRESH_SCRIPT for f in got.facts)


def test_ended_is_read_from_the_active_session_series_when_it_has_an_onset(platform):
    """拐点按「每分钟记下的语句总耗时」定(它比活跃会话早一分钟偏离、末尾也没回落)时,冲高回没回落按活跃会话序列看:
    活跃会话已经回到基线,照样核对主导语句。"""
    stmt = [{"minute_ts": m, "stmt_cnt": "9", "slow_cnt": "1", "avg_ms": "10",
             "total_ms": "90000" if i >= 30 else "900", "cpu_ms": "1", "io_ms": "1", "lock_ms": "0"}
            for i, m in enumerate(_minutes())]
    runner = _ended(**{onset_series.STMT_HIST: stmt})
    got = onset.detect_onset(runner, object(), START, END)
    assert got.db_at == "2026-12-11 09:30:00"                                   # 拐点出自语句总耗时那条
    assert window_sql.HISTORY_SCRIPT in _names(runner)
    assert any(f.source == "sql:" + window_sql.HISTORY_SCRIPT for f in got.facts)


@pytest.mark.parametrize("over, fail, why", [
    ({window_sql.USER_SCRIPT: []}, (), "语句统计视图里没有它的执行用户"),
    ({window_sql.USER_SCRIPT: [{"query": "UPDATE acct.t_account SET bal = $1", "user_name": None}]}, (),
     "语句统计视图里没有它的执行用户"),
    ({}, (window_sql.USER_SCRIPT,), window_sql.USER_SCRIPT),
])
def test_no_statement_user_is_noted_in_the_basis_not_raised(platform, over, fail, why):
    """执行用户取不到(视图里没有、用户为空、脚本出错):不记这条、不抛,换计划照记,依据里写明没取到。"""
    runner = _ended(**over)
    runner.fail = set(fail)
    got = onset.detect_onset(runner, object(), START, END)
    assert any(f.source == "sql:" + window_sql.HISTORY_SCRIPT for f in got.facts)
    assert not any(f.source == window_sql.USER_SOURCE for f in got.facts)
    assert "；拐点后涨得最多的语句 %s 换了执行计划，单次平均为此前的 6.0 倍（执行历史与所读表的统计见台账；执行用户没取到：" % SID \
        in got.basis and why in got.basis


def test_no_time_left_skips_the_statement_user(platform, monkeypatch):
    """执行历史与表统计用完了 window_sql.FOLLOW_S:不再取执行用户,依据里写明时限已用完。"""
    now = {"t": 0.0}

    class Slow(Runner):
        def run(self, name, values=None):
            if name == window_sql.TABLES_SCRIPT:
                now["t"] += window_sql.FOLLOW_S
            return super().run(name, values)

    monkeypatch.setattr(onset, "_clock", lambda: now["t"])
    runner = Slow(_ended().rows)
    got = onset.detect_onset(runner, object(), START, END)
    assert any(f.source == "sql:" + window_sql.HISTORY_SCRIPT for f in got.facts)
    assert window_sql.USER_SCRIPT not in _names(runner)
    assert got.basis.endswith("（执行历史与所读表的统计见台账；执行用户没取到：时限已用完）")


def test_hits_carry_the_reading_at_the_window_end(platform):
    """拐点实测与依据都带上序列最后一个点(时段末)的读数:冲高回没回落、此刻是多少,写作时照抄。"""
    got = onset.detect_onset(_db(), object(), START, END)
    db_hit = next(f for f in got.facts if f.slot == F.SLOT_TIME and f.summary.startswith("库内拐点"))
    plat = next(f for f in got.facts if f.slot == F.SLOT_TIME and f.summary.startswith("平台监控拐点"))
    assert "倍)，时段末（09:40）" in db_hit.summary and "倍)，时段末（09:40）90.0" in plat.summary
    assert "时段末（09:40）" in got.basis
