"""所问时段凑不出对比快照对时,找时段内活跃会话涨得最多的语句,核对它的单次耗时与执行计划(v1.7.0)。

告警已恢复的 CPU 冲高(约 19 分钟)落在整点快照之间:没有对比快照对,首诊没有语句增量;那条语句是「单次变慢」,
按既有口径不成候选,首诊只能停在「时段实测确证不到具体对象」,模型自己也没查到根因。钉住:
  1. 时段与之前同长一段各取一次 diag.asp_sql_series(前 TOP_SQL 条语句,行数有上限),平均活跃会话涨得最多的是线索;
  2. 只拿这一条语句查 sqltune.exec_history(近 HISTORY_DAYS 天按小时的单次耗时与计划指纹):时段里的单次平均是此前的
     RATIO 倍以上(与语句增量判单次变慢同一倍数)、且计划指纹变了,两样都成立才记一条实测并作定向查证(B_SQL)的线索;
     少一样都不记,也不多取后面两样;
  3. 计划里读到的表再取一次统计新鲜度与目录行数(各一次,表名只认标识符):上次收集时刻、统计行数与实时行数,只写实测;
  4. 首诊因此不再停在「确证不到具体对象」,调度计划先查这条语句的计划;判断模板按潜在根因预填这条语句、
     missing 写明还要核实计划为什么变;候选仍由取计划那一步按既有规则给(这里不新增候选);
  5. 有对比快照对(有语句增量)、或问的是此刻(没有时段)时不走这一路,诊断题的单次变慢类行为不变。
"""
import json
import types

import pytest

from common.evidence.ledger import from_triage_pack
from common.evidence.submission import prepare_submission
from common.inspect import onset_series
from common.triage import pack, potential, running_sql, sql_delta, summary, window_sql

SID, OTHER = "2718406935", "1021684732"
BEGIN, END = "2026-12-12 18:42:19", "2026-12-12 19:44:25"
TEXT = "SELECT t.txn_no, t.ref_no, t.mch_no, t.amount, c.amount AS chan_amount, c.fee FR"
OLD_PLAN = ("Datanode Name: dn_6001\nHash Join  (cost=1080883.14..3358373.15 rows=28362095 width=128)\n"
            "  ->  Seq Scan on t_chan_txn c  (cost=0.00..1.00 rows=1 width=64)\n"
            "  ->  Hash\n        ->  Seq Scan on t_txn t  (cost=0.00..2.00 rows=725000 width=64)")
NEW_PLAN = ("Datanode Name: dn_6001\nNested Loop  (cost=0.00..40431.58 rows=1605 width=130) "
            "(actual time=4064.359..1016089.250 rows=23 loops=1)\n"
            "  ->  Index Scan using idx_txn_date_shard on t_txn t  (cost=0.00..8.27 rows=1 width=64) "
            "(actual time=11.602..2900.000 rows=725000 loops=1)\n"
            "  ->  Index Scan using idx_chan_ref on t_chan_txn c  (cost=0.00..8.27 rows=1 width=64) "
            "(actual time=0.007..1.369 rows=0 loops=725000)")


def _minute(m, sid, rows, points=4, text=TEXT):
    return {"minute_ts": "2026-12-12 %s:00" % m, "sql_id": sid, "sample_rows": str(rows), "sample_points": str(points),
            "avg_active": "%.2f" % (rows / points), "query_sample": text if sid == SID else "COMMIT"}


CUR = [r for m in ("18:54", "18:55", "18:56", "18:57") for r in (_minute(m, SID, 140), _minute(m, OTHER, 20))]
BEFORE = [r for m in ("17:40", "17:41", "17:42") for r in (_minute(m, OTHER, 20), _minute(m, "0", 0))]


def _hour(day, avg, sig, plan=""):
    return {"hour": "2026-12-%02d 18:00" % day, "runs": "40", "avg_ms": str(avg), "max_ms": str(avg * 1.1),
            "plan_sig": sig, "query_plan": plan}


HISTORY = [_hour(6, 176650.0, "07bf", OLD_PLAN), *[_hour(d, 175000.0, "07bf") for d in range(7, 12)],
           _hour(12, 1134960.0, "c8e8", NEW_PLAN)]
FRESH = [{"schemaname": "acct", "relname": "t_txn", "n_live_tup": "329000000", "n_dead_tup": "0",
          "last_analyze": "never", "last_autoanalyze": "2026-12-11 17:51:44"},
         {"schemaname": "acct", "relname": "t_chan_txn", "n_live_tup": "203000000", "n_dead_tup": "0",
          "last_analyze": "never", "last_autoanalyze": "2026-12-12 16:37:16"}]
TABLES = [{"nspname": "acct", "relname": "t_txn", "reltuples": "300000000"},
          {"nspname": "acct", "relname": "t_chan_txn", "reltuples": "203000000"}]


class Runner:
    def __init__(self, cur=CUR, before=BEFORE, history=HISTORY, fresh=FRESH, tables=TABLES, snaps=()):
        self.cur, self.before, self.history, self.fresh, self.tables, self.snaps = cur, before, history, fresh, tables, snaps
        self.calls = []

    def run(self, name, values=None):
        values = dict(values or {})
        self.calls.append((name, values))
        if name == window_sql.SERIES_SCRIPT:
            return list(self.cur if values["begin_time"] >= BEGIN else self.before)
        if name == window_sql.HISTORY_SCRIPT:
            return list(self.history) if str(values.get("sid")) == SID else []
        if name == window_sql.FRESH_SCRIPT:
            return list(self.fresh)
        if name == window_sql.TABLES_SCRIPT:
            return list(self.tables)
        if name == "wdr.snapshots":
            return list(self.snaps)
        return []

    def names(self):
        return [n for n, _ in self.calls]


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(running_sql, "SAMPLE_INTERVAL_S", 0.0)


# ---------------------------------------------------------------- 阈值与上限不新造

def test_limits_and_ratio_are_the_existing_ones():
    assert window_sql.RATIO == sql_delta._RATIO_THRESHOLD
    assert (window_sql.TOP_SQL, window_sql.ROW_LIMIT) == (onset_series.TOP_SQL, onset_series.ROW_LIMIT)


# ---------------------------------------------------------------- 线索语句

def test_the_leader_is_the_statement_whose_active_sessions_grew_most():
    lead = window_sql.leader(CUR, BEFORE)
    assert (lead.sql_id, lead.before, lead.during, lead.text) == (SID, 0.0, 35.0, TEXT)


def test_no_leader_without_growth():
    assert window_sql.leader(BEFORE, CUR) is None
    assert window_sql.leader([], BEFORE) is None


# ---------------------------------------------------------------- 单次耗时与计划

def test_plan_shift_needs_both_a_slower_call_and_a_new_plan():
    shift = window_sql.plan_shift(HISTORY, BEGIN, END)
    assert (shift.changed_at, shift.before_sig, shift.during_sig) == ("2026-12-12 18:00", "07bf", "c8e8")
    assert (shift.before_ms, shift.during_ms, shift.days) == (175000.0, 1134960.0, 6)      # 此前取各小时的中位数
    assert (shift.before_head, shift.during_head) == ("Hash Join", "Nested Loop")
    assert shift.tables == ("t_txn", "t_chan_txn")
    assert shift.misestimate == ("t_txn", 1, 725000)             # 新计划里扫 t_txn 估算 1 行、实际 72.5 万行


@pytest.mark.parametrize("history", [
    [*HISTORY[:-1], _hour(12, 1134960.0, "07bf")],                    # 计划没变,只是慢
    [*HISTORY[:-1], _hour(12, 300000.0, "c8e8", NEW_PLAN)],           # 换了计划,单次没到 2 倍
    [*HISTORY[:-1], _hour(12, 1134960.0, "")],                        # 没记计划
    [_hour(12, 1134960.0, "c8e8", NEW_PLAN)],                         # 没有此前的历史
])
def test_no_shift_when_either_side_is_missing(history):
    assert window_sql.plan_shift(history, BEGIN, END) is None


# ---------------------------------------------------------------- 取数

def test_observe_records_the_shift_and_the_table_stats_with_bounded_calls():
    runner = Runner()
    facts, notes = window_sql.observe(runner, BEGIN, END, deadline=float("inf"))
    assert notes == []
    series = [v for n, v in runner.calls if n == window_sql.SERIES_SCRIPT]
    assert [(v["top"], v["limit"]) for v in series] == [(window_sql.TOP_SQL, window_sql.ROW_LIMIT)] * 2
    assert [v["begin_time"] for v in series] == [BEGIN, "2026-12-12 17:40:13"]
    assert (window_sql.HISTORY_SCRIPT, {"sid": int(SID), "days": window_sql.HISTORY_DAYS}) in runner.calls
    assert [v["names"] for n, v in runner.calls if n in (window_sql.FRESH_SCRIPT, window_sql.TABLES_SCRIPT)] == \
        ["'t_txn','t_chan_txn'"] * 2
    shift, txn, chan = facts
    assert shift.metric == window_sql.METRIC and shift.objects == (SID, "acct.t_txn", "acct.t_chan_txn")
    assert shift.summary.startswith("所问时段 18:42–19:44 里活跃会话涨得最多的语句 %s（%s）：平均活跃会话 0.0 → 35.0 个" % (SID, TEXT))
    assert "2026-12-12 18:00 那一小时起执行计划变了（计划指纹 07bf → c8e8，首个算子 Hash Join → Nested Loop）" in shift.summary
    assert shift.summary.endswith("时段内单次平均 1134960.0 ms，是此前 6 天同一语句单次平均约 175000.0 ms 的 6.5 倍"
                                  "；新计划里 t_txn 的行数估算偏差：估算 1 行、实际 725000 行"
                                  "；执行次数没变：此前 6 天每天 18:00 那一小时都执行、每天 40 次，时段内 40 次")
    assert window_sql.misestimate_of(shift) == ("t_txn", 1, 725000)
    # t_txn 最近一次收集早于换计划、统计行数少于实时行数:记成「统计早于换计划」;t_chan_txn 行数一致,不算
    assert txn.metric == window_sql.STATS_STALE_METRIC and txn.objects == ("acct.t_txn",)
    assert chan.metric == window_sql.STATS_METRIC
    assert txn.summary == ("语句 %s 读的表 acct.t_txn：最近一次收集统计 2026-12-11 17:51:44（自动收集），"
                           "早于它换计划的 2026-12-12 18:00 那一小时；统计行数（reltuples）300000000，"
                           "实时行数（n_live_tup）329000000" % SID)
    assert "最近一次收集统计 2026-12-12 16:37:16（自动收集）" in chan.summary


def test_no_leader_or_no_shift_stops_early():
    quiet = Runner(cur=BEFORE)
    assert window_sql.observe(quiet, BEGIN, END, deadline=float("inf")) == ((), [])
    assert quiet.names() == [window_sql.SERIES_SCRIPT] * 2
    flat = Runner(history=[*HISTORY[:-1], _hour(12, 1134960.0, "07bf")])
    assert window_sql.observe(flat, BEGIN, END, deadline=float("inf")) == ((), [])
    assert window_sql.FRESH_SCRIPT not in flat.names()


def test_bad_table_names_are_not_sent():
    plan = NEW_PLAN.replace("on t_txn t", "on \"t_txn'); drop\" t")
    runner = Runner(history=[*HISTORY[:-1], _hour(12, 1134960.0, "c8e8", plan)])
    window_sql.observe(runner, BEGIN, END, deadline=float("inf"))
    assert [v["names"] for n, v in runner.calls if n == window_sql.FRESH_SCRIPT] == ["'t_chan_txn'"]


def test_no_time_left_does_nothing():
    runner = Runner()
    assert window_sql.observe(runner, BEGIN, END, deadline=0.0) == ((), [])
    assert runner.calls == []


# ---------------------------------------------------------------- 首诊端到端

def _triage(tmp_path, runner, begin=BEGIN, end=END, query="告警：CPU使用率过高，当前值 93%，阈值 85%"):
    return pack.collect_triage(runner, query_text=query, begin_time=begin, end_time=end,
                               env_profile=types.SimpleNamespace(param_layer={}), kb_dir=tmp_path / "missing",
                               detail_dir=tmp_path)


def test_the_shift_becomes_a_b_sql_lead_and_a_potential_template(tmp_path):
    result = _triage(tmp_path, Runner())
    shift = next(ev for ev in result.evidence if ev.metric == window_sql.METRIC)
    assert not result.candidate_causes                                            # 候选仍由取计划那一步给
    assert result.stop_decision.code != "STOP_EVIDENCE_INSUFFICIENT"
    branch = next(b for b in result.dispatch_plan.branches if b.id == "B_SQL")
    assert SID in branch.args
    tpl = summary.build_judgment_template(result)
    assert tpl["status"] == "potential"
    (root,) = tpl["root_causes"]
    assert root["title"] == potential.PLAN_SHIFT_TITLE % SID + potential.STALE_TITLE % ("acct.t_txn", 300000000, 329000000)
    assert root["missing"] == potential.STALE_MISSING % "acct.t_txn"
    assert [(a["kind"], a["role"]) for a in tpl["actions"]] == [("收集统计信息", "止血"), ("收集统计信息", "根治")]
    assert shift.id in root["evidence_ids"]
    assert all(ev.id in root["evidence_ids"] for ev in result.evidence if window_sql.is_stats(ev))
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    assert "- [%s] 所问时段" % shift.id in out and len(out.encode("utf-8")) <= summary.stdout_budget(result)
    sample = json.loads(out.rstrip("\n").split("\n")[-2])
    checked = prepare_submission(from_triage_pack(result), sample)
    assert checked.result.ok, checked.result.violations


def test_now_questions_do_not_take_this_path(tmp_path):
    runner = Runner()
    pack.collect_triage(runner, query_text="CPU 很高", env_profile=types.SimpleNamespace(param_layer={}),
                        kb_dir=tmp_path / "missing", detail_dir=tmp_path)
    assert window_sql.HISTORY_SCRIPT not in runner.names() and window_sql.SERIES_SCRIPT not in runner.names()


def test_a_window_with_statement_deltas_does_not_take_this_path(tmp_path, monkeypatch):
    item = sql_delta.SqlDeltaItem(sql_id="42", query_sample="select 1", user_name="u", cur_calls=10, base_calls=10,
                                  cur_db_ms=5000.0, base_db_ms=1000.0, delta_db_ms=4000.0, cur_avg_ms=500.0,
                                  base_avg_ms=100.0, calls_ratio=1.0, avg_time_ratio=5.0, driver="per_call_slower",
                                  delta_share_pct=100.0, is_new_sql=False)
    monkeypatch.setattr(pack.tsql, "analyze_sql_deltas", lambda *a, **k: (item,))
    runner = Runner()
    result = _triage(tmp_path, runner)
    assert window_sql.HISTORY_SCRIPT not in runner.names()                       # 有语句增量:不往下核对
    assert not any(ev.source == window_sql.SOURCE for ev in result.evidence)


def _tasks(**snaps):
    tasks, _ = pack._build_triage_tasks(Runner(), query_text="", begin_time=BEGIN, end_time=END, **snaps)
    return tasks


def test_the_series_join_the_first_batch_only_without_a_comparison_pair():
    assert {window_sql.TASK_DURING, window_sql.TASK_BEFORE} <= set(_tasks(begin_snap=None, end_snap=None,
                                                                          base_begin_snap=None, base_end_snap=None))
    paired = _tasks(begin_snap=12, end_snap=13, base_begin_snap=11, base_end_snap=12)
    assert "diag.sql_baseline_compare" in paired and window_sql.TASK_DURING not in paired


def test_follow_uses_the_series_taken_in_the_first_batch_and_its_own_time():
    """两段序列随首诊第一批并发取(tasks);线索成立后的执行历史另给 FOLLOW_S,时间不够时记一条降级、不静默。"""
    runner = Runner()
    raw = {key: task() for key, task in window_sql.tasks(runner, BEGIN, END).items()}
    assert set(raw) == {window_sql.TASK_DURING, window_sql.TASK_BEFORE}
    facts, notes = window_sql.follow(runner, raw, BEGIN, END, deadline=0.0)
    assert facts == () and notes == [window_sql.SKIP_NOTE]
    facts, notes = window_sql.follow(runner, raw, BEGIN, END, deadline=float("inf"))
    assert [f.metric for f in facts] == [window_sql.METRIC, window_sql.STATS_STALE_METRIC, window_sql.STATS_METRIC]
    assert window_sql.follow(runner, {}, BEGIN, END, deadline=float("inf")) == ((), [])


@pytest.mark.parametrize("plan, expected", [
    (NEW_PLAN, ("t_txn", 1, 725000)),
    (OLD_PLAN, None),                                                               # 没有实际行数
    ("Seq Scan on t_txn t  (cost=0.00..1.00 rows=384451 width=8) (actual time=1..2 rows=725000 loops=1)", None),  # 偏差不到 10 倍
    ("Seq Scan on t_txn t  (cost=0.00..1.00 rows=1 width=8) (actual time=1..2 rows=9000 loops=1)", None),         # 实际不到 1 万行
])
def test_misestimate_uses_the_existing_undercount_rule(plan, expected):
    """估算行数不到实际的 statsrows.ROWS_RATIO、实际过了 statsrows.ROWS_MIN 才算(与统计少估同一口径)。"""
    assert window_sql.misestimate(plan) == expected


# ---------------------------------------------------------------- 同一份执行历史里的逐日次数(v1.7.0)

def test_the_shift_carries_the_daily_runs_from_the_same_history():
    """执行次数有没有变、是不是每天同一小时都跑,都从换计划用的同一份执行历史里取:此前每天同一小时 40 次,时段内 40 次。"""
    shift = window_sql.plan_shift(HISTORY, BEGIN, END)
    assert shift.daily == window_sql.Daily(6, ("18",), 40, 40, 40) and shift.daily.unchanged
    fact = window_sql._shift_fact(window_sql.Leader(SID, 0.0, 12.0, TEXT), shift, BEGIN, END, (SID,))
    assert "；执行次数没变：此前 6 天每天 18:00 那一小时都执行、每天 40 次，时段内 40 次" in fact.summary
    assert window_sql.daily_of(fact) == (True, 6, "18:00", "40", 40)
    assert window_sql.misestimate_of(fact) == ("t_txn", 1, 725000)              # 别的子句照旧认得


def test_more_runs_today_is_not_called_unchanged():
    history = [*HISTORY[:-1], {**_hour(12, 1134960.0, "c8e8", NEW_PLAN), "runs": "80"}]
    shift = window_sql.plan_shift(history, BEGIN, END)
    assert shift.daily.during == 80 and not shift.daily.unchanged
    fact = window_sql._shift_fact(window_sql.Leader(SID, 0.0, 12.0, TEXT), shift, BEGIN, END, (SID,))
    assert "执行次数没变" not in fact.summary and window_sql.daily_of(fact) == (False, 6, "18:00", "40", 80)


@pytest.mark.parametrize("history", [
    [h for h in HISTORY if not h["hour"].startswith("2026-12-09")],           # 中间缺一天:不说每天都跑
    [_hour(11, 175000.0, "07bf", OLD_PLAN), _hour(12, 1134960.0, "c8e8", NEW_PLAN)],   # 此前只有一天
])
def test_no_daily_claim_with_a_gap_or_a_single_day(history):
    shift = window_sql.plan_shift(history, BEGIN, END)
    assert shift is not None and shift.daily is None
    fact = window_sql._shift_fact(window_sql.Leader(SID, 0.0, 12.0, TEXT), shift, BEGIN, END, (SID,))
    assert window_sql.daily_of(fact) is None
