"""首诊 r2 补的几路候选(1.6.1-r2):连接构成、同一过程拉起两份、大表统计失真、事务控制不当业务元凶、变更时刻不算过去时段。

机制:
  · 问连接数时首诊原先看不到空闲连接(会话采样只取非空闲),某应用占着大量空闲连接这条线没有候选(conn_mix);
  · 锁链的持锁方与等待方在跑同一条语句时,候选写成重复拉起,处置改成查清为什么拉起两份、只留一份,
    不再挂锁等待超时参数(lock_dup);
  · 大表统计记成 0 行 / 从没收集 / 实际是统计的几倍时给候选,收集统计信息的处置(stats_skew);
  · COMMIT 等事务控制语句不当业务元凶(慢提交除外);
  · 过去的时间词只落在「昨晚上线了」这类变更分句里、现象没说已恢复时,问的是此刻。
"""
import json
import types

import pytest

from common.evidence import action_policy
from common.evidence.ledger import from_triage_pack
from common.evidence.schema import ActionItem
from common.evidence.submission import prepare_submission
from common.env_profile import apps as app_conns
from common.triage import conn_mix, lock_dup, pack, running_sql, stats_skew, summary
from common.triage.candidates import action_candidates, historical_question
from common.triage.sql_delta import analyze_sql_deltas, is_txn_control
from test_triage_running_sql_units import _row  # noqa: E402
from test_waiter_digest_units import _session  # noqa: E402

CONN_Q = "连接数快到上限了，是谁占的？"
SLOW_Q = "昨晚上线了一个版本（大约 5 个半小时前），今天库明显变慢了，要不要回滚？"


class Runner:
    def __init__(self, scripts=None, snapshot=()):
        self.scripts, self.snapshot, self.calls = dict(scripts or {}), list(snapshot), []

    def run(self, name, values=None):
        self.calls.append((name, dict(values or {})))
        if name == "emergency.snapshot_capture":
            return list(self.snapshot)
        return list(self.scripts.get(name, ()))


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(running_sql, "SAMPLE_INTERVAL_S", 0.0)


def _triage(tmp_path, query, env_profile=None, **kw):
    runner = Runner(**kw)
    return runner, pack.collect_triage(runner, query_text=query, env_profile=env_profile, kb_dir=tmp_path / "missing",
                                       detail_dir=tmp_path)


# CONN_ROWS 共 431 个客户端连接:上限 500 时使用率 86.2%,算逼近上限(空闲连接大户只在逼近上限时作候选)
CONN_ENV = types.SimpleNamespace(param_layer={"max_connections": "500"})


def _gate_ok(result, query):
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    assert len(out.encode("utf-8")) <= summary.stdout_budget(result)
    sample = json.loads(out.rstrip("\n").split("\n")[-2])
    checked = prepare_submission(from_triage_pack(result, query_text=query), sample)
    assert checked.result.ok, checked.result.violations
    return out, sample


def _actions_ok(result, cid):
    choices = [c for c in action_candidates(result) if c["cause_candidate_id"] == cid]
    for choice in choices:
        assert list(action_policy.field_errors(ActionItem.from_dict(choice["action"]))) == [], choice
    return [c["candidate_id"] for c in choices]


# ---------------------------------------------------------------- 连接构成

def _conn(app, state, n, oldest=0, newest=0, idle=0):
    return {"datname": "db1", "usename": "u", "app_name": app, "client_ip": "10.0.0.1", "state": state,
            "conn_cnt": n, "max_xact_sec": 0, "oldest_conn_sec": oldest, "newest_conn_sec": newest, "max_idle_sec": idle}


CONN_ROWS = [_conn("app-idle", "idle", 300, oldest=7200, newest=20, idle=7000), _conn("app-busy", "active", 120),
             _conn("app-busy", "idle", 10, oldest=90000, newest=80000, idle=30), _conn("app-x", "idle in transaction", 1)]


@pytest.mark.parametrize("question, expected", [
    (CONN_Q, True), ("连接池满了，应用拿不到连接", True), ("报 too many clients", True), ("会话数暴涨", True),
    ("查询变慢了", False), ("CPU 很高", False),
])
def test_connection_questions(question, expected):
    assert conn_mix.relevant(question) is expected


def test_connection_mix_sums_by_app_and_names_the_idle_hoarder():
    mix, idle = conn_mix.evidence(CONN_ROWS, "500")
    assert mix["value"] == 431 and "objects" not in mix
    assert mix["summary"].startswith(
        "此刻客户端连接共 431 个（不含内核后台线程），连接使用率 86.2%（431 / max_connections = 500），"
        "按状态：空闲 310、活跃 120、事务中空闲 1；按应用：" + app_conns.app_text(app_conns.by_app(CONN_ROWS)[0]))
    assert mix["breakdown"] == (("idle", 310), ("active", 120), ("idle in transaction", 1))
    assert idle["objects"] == ("app-idle", "u") and idle["value"] == 300 and idle["contribution_pct"] == 69.6
    assert idle["summary"].startswith("应用 app-idle 取走的连接没有归还：连接几乎全部空闲却还在新建，疑似连接泄漏；"
                                      "它（数据库账号 u）占着 300 个空闲连接（该应用共 300 个连接；空闲连接占此刻全部 431 个"
                                      "客户端连接的 69.6%，上限 max_connections = 500），导致连接数逼近上限；"
                                      "空闲连接最早一条已连 2.0 小时、最晚一条 20 秒前建立、空闲最长 1.9 小时")
    assert idle["summary"].endswith(conn_mix.LEAK_TAIL) and idle["breakdown"] == (("idle", 300),)   # 疑似泄漏的写法见 test_triage_conn_leak_units


def test_the_mix_uses_the_shared_by_app_totals():
    """按应用合计用 env_profile.apps.by_app:跨地址合并、不含内核后台线程;没设应用名的写 UNSET_APP。"""
    rows = [{**_conn("", "idle", 120, oldest=900, newest=30, idle=800), "client_ip": "10.0.0.%d" % i} for i in (1, 2)]
    rows += [{**_conn("WDRSnapshot", "idle", 1), "client_ip": "local"}]
    mix, idle = conn_mix.evidence(rows, "270")
    assert mix["value"] == 240 and "WDRSnapshot" not in mix["summary"] and "连接使用率 88.9%" in mix["summary"]
    assert idle["objects"] == (app_conns.UNSET_APP, "u") and "来自 2 个客户端地址" in mix["summary"]
    assert conn_mix.owner(type("I", (), {"objects": idle["objects"]})()) == "应用负责人"


def test_old_whitelist_rows_have_no_connection_ages():
    """旧白名单没有时间列:时间是 None,不写已连多久,也不当成「刚建立」。"""
    rows = [{k: v for k, v in _conn("app-a", "idle", 200).items() if not k.endswith("_conn_sec") and k != "max_idle_sec"}]
    _mix, idle = conn_mix.evidence(rows, "240")
    assert "已连" not in idle["summary"] and "空闲连接还在新增" not in idle["summary"]
    assert idle["summary"].endswith("导致连接数逼近上限")


def test_a_full_fetch_says_the_totals_may_be_short():
    rows = [{**_conn("app-%d" % (i % 3), "active", 1), "client_ip": "10.0.%d.%d" % (i // 250, i % 250)}
            for i in range(app_conns.ROW_LIMIT)]
    assert "合计可能偏少" in conn_mix.evidence(rows)[0]["summary"]
    assert "合计可能偏少" not in conn_mix.evidence(rows[:-1])[0]["summary"]


def test_no_hoarder_when_idle_connections_are_few_or_spread():
    rows = [_conn("app-a", "idle", conn_mix.IDLE_MIN - 1), _conn("app-b", "active", 20)]
    assert [f["source"] for f in conn_mix.evidence(rows)] == [conn_mix.MIX_SOURCE]
    assert conn_mix.observe(()) == ()


def test_connection_question_queries_the_mix_and_gives_a_candidate(tmp_path):
    runner, result = _triage(tmp_path, CONN_Q, CONN_ENV, scripts={conn_mix.SCRIPT: CONN_ROWS})
    assert (conn_mix.SCRIPT, {"limit": app_conns.ROW_LIMIT}) in runner.calls
    item = next(ev for ev in result.evidence if ev.source == conn_mix.IDLE_SOURCE)
    (cause,) = [c for c in result.candidate_causes if c["candidate_id"] == item.id]
    assert (cause["title"], cause["primary_object"]) == (conn_mix.LEAK_TITLE % "app-idle", "应用 app-idle")   # 样例满足疑似泄漏
    assert _actions_ok(result, item.id) == ["A-%s-APP" % item.id, "A-%s-CHECK" % item.id]
    _gate_ok(result, CONN_Q)


def test_other_questions_do_not_query_the_connection_mix(tmp_path):
    runner, _ = _triage(tmp_path, "查询变慢了")
    assert conn_mix.SCRIPT not in [name for name, _ in runner.calls]


# ---------------------------------------------------------------- 问连接数:量级核对

def _coverage_items():
    from types import SimpleNamespace as NS
    mix = NS(id="E1", source=conn_mix.MIX_SOURCE, metric=conn_mix.MIX_METRIC, value=400,
             breakdown=(("idle", 300), ("active", 100)))
    lock = NS(id="E2", source="triage.lock_chain", metric="root_waiters", value=12, breakdown=())
    app = NS(id="E3", source=conn_mix.IDLE_SOURCE, metric=conn_mix.IDLE_METRIC, value=200,
             breakdown=(("idle", 200), ("active", 20)))
    return [mix, lock, app]


def test_coverage_counts_lock_waiters_and_the_named_app_against_client_connections():
    items = _coverage_items()
    only_lock = conn_mix.coverage(items, [{"candidate_id": "E2"}])
    assert (only_lock.explained, only_lock.total, only_lock.rest, only_lock.rest_state) == (12, 400, 388, "idle")
    assert only_lock.short
    both = conn_mix.coverage(items, [{"candidate_id": "E2"}, {"candidate_id": "E3"}])
    assert (both.explained, both.short, both.rest_state) == (232, False, "idle")   # 点名应用按它的全部连接算
    assert conn_mix.coverage(items[1:], [{"candidate_id": "E2"}]) is None              # 没有连接构成那条
    assert conn_mix.coverage(items, []) is None


def test_a_short_coverage_names_the_gap_and_gives_a_record_command():
    cov = conn_mix.coverage(_coverage_items(), [{"candidate_id": "E2"}])
    head, command = conn_mix.coverage_lines(cov, "diagnose.py", "/l.json", "h", (conn_mix.COVER_RECORD.skill,))
    assert head.startswith("量级核对：所选候选只解释了 12 / 400 个客户端连接，其余 388 个（主要是 state=idle 的空闲连接）还没解释")
    assert command == "diagnose.py record --session h --ledger /l.json -- gaussdb-health --include overview,conn"
    (alone,) = conn_mix.coverage_lines(cov, "diagnose.py", "/l.json", "h", ())
    assert alone.endswith("补上按应用的连接构成再提交。")


def _spread_idle(apps=8, each=40):
    """空闲连接分散在多个应用(每个都不到 IDLE_MIN):没有空闲连接大户候选。"""
    return [_conn("app-%d" % i, "idle", each, oldest=3600, newest=1800, idle=1700) for i in range(apps)] + [
        _conn("app-busy", "active", 10)]


def test_a_lock_candidate_that_explains_few_connections_does_not_say_render_now(tmp_path):
    scripts, sessions = _dup_scripts()
    _, result = _triage(tmp_path, CONN_Q, scripts={**scripts, conn_mix.SCRIPT: _spread_idle()}, snapshot=sessions)
    assert result.candidate_causes and not any(ev.source == conn_mix.IDLE_SOURCE for ev in result.evidence)
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    assert "下一步直接 render" not in out and "整段照抄执行即提交" not in out
    assert "量级核对：所选候选只解释了 1 / 330 个客户端连接，其余 329 个（主要是 state=idle 的空闲连接）还没解释" in out
    mix = next(ev for ev in result.evidence if ev.source == conn_mix.MIX_SOURCE)
    assert "- [%s] 此刻客户端连接共 330 个" % mix.id in out                        # 连接构成进 E 列表
    assert len(out.encode("utf-8")) <= summary.stdout_budget(result)


def test_an_idle_hoarder_that_explains_most_connections_passes_the_check(tmp_path):
    _, result = _triage(tmp_path, CONN_Q, CONN_ENV, scripts={conn_mix.SCRIPT: CONN_ROWS})
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    assert "量级核对" not in out


# ---------------------------------------------------------------- 同一过程拉起两份

class _Item:
    def __init__(self, **kw):
        self.__dict__.update({"source": "triage.lock_chain", "metric": "root_waiters", "objects": ("11", "app-j"),
                              "waiter_statements": (), "summary": ""}, **kw)


@pytest.mark.parametrize("holder, waiter, same", [
    ("CALL s.p_job('2026-01-01')", "call  s.p_job('2026-01-01');", True),
    ("CALL s.p_job('2026-01-01')", "CALL s.p_job('2026-01-02')", False),          # 入参不同
    ("UPDATE s.t SET v = 1 WHERE k = $1", "UPDATE s.t SET v = 2 WHERE k = $1", False),
])
def test_duplicate_statement_needs_the_same_text(holder, waiter, same):
    item = _Item(summary="阻塞根会话 11(app-j, state=active) 挡住 1 个等待会话，持锁方语句 " + holder,
                 waiter_statements=({"sessionid": "12", "holder_sessionid": "11", "query": waiter},))
    assert bool(lock_dup.duplicate_statement(item)) is same


def test_waiters_of_another_holder_do_not_count():
    item = _Item(summary="x，持锁方语句 CALL s.p()", waiter_statements=({"holder_sessionid": "99", "query": "CALL s.p()"},))
    assert lock_dup.duplicate_statement(item) == ""


CALL = "CALL s1.p_sync('2026-01-01')"
HOLDER, WAITER = "140000000000501", "140000000000502"


def _dup_scripts():
    pair = dict(waiter_sessionid=WAITER, waiter_pid=WAITER, holder_sessionid=HOLDER, holder_pid=HOLDER,
                waiter_app="app-j", holder_app="app-j", holder_state="active", holder_query=CALL, locktype="transactionid",
                lock_object="", locktag="t:1", holder_mode="ExclusiveLock", waiter_mode="ShareLock", waiter_query=CALL,
                waiter_wait_s="900.0")
    sessions = [_session(HOLDER, app="app-j", query=CALL, block="0", age="1.0", status="none"),
                _session(WAITER, app="app-j", query=CALL, block=HOLDER, age="900.0")]
    return {"lockwait.chain": [{"sessionid": WAITER, "block_sessionid": HOLDER}], "lockwait.pairs": [pair]}, sessions


def test_a_duplicated_call_is_its_own_candidate_without_the_timeout_setting(tmp_path):
    scripts, sessions = _dup_scripts()
    question = "过程 s1.p_sync 今天特别慢，是日志表 s1.t_log 有问题吗？"
    _, result = _triage(tmp_path, question, scripts=scripts, snapshot=sessions)
    (cause,) = [c for c in result.candidate_causes if c["title"] == lock_dup.TITLE]
    ids = set(cause["evidence_ids"])
    assert not any(ev.metric == "lockwait_timeout_seconds" for ev in result.evidence if ev.id in ids)
    codes = _actions_ok(result, cause["candidate_id"])
    assert codes[0] == "A-%s-APP" % cause["candidate_id"] and not any(c.endswith("-XACT") for c in codes)
    _gate_ok(result, question)


def test_duplicate_fix_text_passes_the_action_policy():
    assert action_policy.text_operations(lock_dup.fix_text("app-j 的应用负责人")) == set()


# ---------------------------------------------------------------- 大表统计失真

def _stat(name, frozen_pages, cur_pages, frozen_rows, columns=5, live=0):
    return {"tbl_name": name, "frozen_pages": frozen_pages, "cur_pages": cur_pages, "frozen_tuples": frozen_rows,
            "live_tuples": live, "stat_columns": columns, "last_analyze": "2026-01-01 03:00:00", "last_autoanalyze": "never"}


def test_badly_skewed_big_tables_become_evidence_worst_first():
    rows = [_stat("s.small", 0, 100, 0), _stat("s.fine", 40000, 41000, 900000),
            _stat("s.grown", 20000, 60000, 500000), _stat("s.zero", 30000, 90000, 0, live=2000000),
            _stat("s.never", 0, 20000, 0, columns=0)]
    found = stats_skew.evidence(rows)
    assert [f["objects"][0] for f in found] == ["s.zero", "s.grown"]
    assert found[0]["summary"].startswith("表 s.zero 的统计信息里记的是 0 行（reltuples = 0）、30000 页，实际已有 90000 页、"
                                          "活元组约 2000000 行；上次收集统计信息：手工 2026-01-01 03:00:00、自动 never。")


def test_slow_after_a_change_queries_stats_and_puts_the_stats_candidate_first(tmp_path):
    rows = [_stat("s.zero", 30000, 90000, 0, live=2000000)]
    runner, result = _triage(tmp_path, SLOW_Q, scripts={stats_skew.SCRIPT: rows})
    (name, params), = [(n, v) for n, v in runner.calls if n == stats_skew.SCRIPT]
    assert params["schema_filter"] == stats_skew.SCHEMA_FILTER and params["min_pages"] == stats_skew.BIG_PAGES
    item = next(ev for ev in result.evidence if ev.source == stats_skew.SOURCE)
    assert result.candidate_causes[0]["candidate_id"] == item.id
    assert result.candidate_causes[0]["primary_object"] == "s.zero"
    assert _actions_ok(result, item.id)[0] == "A-%s-STATS" % item.id
    _gate_ok(result, SLOW_Q)


def test_window_questions_do_not_query_stats(tmp_path):
    runner = Runner()
    pack.collect_triage(runner, query_text="变慢了", begin_time="2026-01-01 10:00:00", end_time="2026-01-01 10:10:00",
                        kb_dir=tmp_path / "missing", detail_dir=tmp_path)
    assert stats_skew.SCRIPT not in [name for name, _ in runner.calls]


# ---------------------------------------------------------------- 事务控制与过去时段

@pytest.mark.parametrize("text, avg, calls, excluded", [
    ("COMMIT", 2.0, 100000, True), ("commit;", None, None, True), ("BEGIN", 0.1, 10, True),
    ("SET search_path TO s", 0.1, 10, True), ("ROLLBACK", 1.0, 10, True),
    ("COMMIT", 300.0, 100000, False),                                       # 慢提交照常入榜
    ("SELECT 1", 1.0, 10, False), ("UPDATE s.t SET v = 1", 1.0, 10, False),
])
def test_transaction_control_is_not_a_business_culprit(text, avg, calls, excluded):
    assert is_txn_control(text, avg, calls) is excluded


def test_cumulative_ranking_skips_a_fast_commit():
    rows = [{"unique_sql_id": "1", "query": "COMMIT", "calls": 900000, "total_sec": 1800.0, "avg_ms": 2.0},
            {"unique_sql_id": "2", "query": "SELECT v FROM s.t WHERE k = $1", "calls": 1000, "total_sec": 50.0,
             "avg_ms": 50.0}]
    items = analyze_sql_deltas(top_sql_rows=rows)
    assert [(i.sql_id, i.is_maintenance) for i in items] == [("2", False), ("1", True)]
    assert items[0].delta_share_pct == 100.0


@pytest.mark.parametrize("question, past", [
    (SLOW_Q, False), ("昨晚上线后，一直到现在都很慢", False),
    ("昨晚 22:00 到 22:30 为什么突然变慢？", True), ("昨晚升级后慢了半小时", True),
    ("昨晚上线了，今天早上慢了一阵，后来好了", True), ("昨天下午 IO 很高", True),
])
def test_a_past_change_with_a_current_symptom_is_not_a_past_question(question, past):
    assert historical_question(question) is past


def test_stdout_budget_grows_with_candidates_of_different_sources():
    from types import SimpleNamespace as NS

    def pack_of(*sources):
        evidence = [NS(id="E%d" % (i + 1), source=src) for i, src in enumerate(sources)]
        return NS(evidence=evidence, candidate_causes=[{"candidate_id": ev.id} for ev in evidence])
    assert summary.stdout_budget(pack_of("lockwait.chain")) == summary.MAX_SUMMARY_BYTES
    assert summary.stdout_budget(pack_of(*["lockwait.chain"] * 8)) == summary.MAX_SUMMARY_BYTES   # 同一种来源不加
    assert (summary.stdout_budget(pack_of("lockwait.chain", "lockwait.chain", "triage.commit_wait"))
            == summary.MAX_SUMMARY_BYTES + summary.EXTRA_PER_CANDIDATE_BYTES)
    assert summary.stdout_budget(pack_of(*("src.%d" % i for i in range(9)))) == summary.MAX_MULTI_BYTES


def test_a_fact_line_that_does_not_fit_is_shortened_not_dropped():
    fact = "- [E5] " + "此刻在 CPU 上的会话集中在一条语句，" * 20
    lines = ["实例：x", "候选 E5 标题｜已核实证据组 E5", fact, "处置 A-E5-APP（根因 E5）" + "限流" * 40]
    out = summary._trim_to_limit(lines, "", 600)
    assert len(out.encode("utf-8")) <= 600
    kept = next(line for line in out.splitlines() if line.startswith("- [E5]"))
    assert kept.endswith("…") and len(kept.encode("utf-8")) >= summary.MIN_PARTIAL_FACT_BYTES
    assert "处置 A-E5-APP" not in out and out.splitlines()[-1] == "…（详见明细）"
