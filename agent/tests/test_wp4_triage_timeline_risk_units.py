"""WP4 单元测试:时间线与可信度、处置风险量化、时间模型与发作形状、SQL 拆解、预算停止规则、
首诊包并发采集与超时降级、single/fanout 并行调度计划(RULINGS 第三节)、变更追溯技能。"""
from __future__ import annotations

import datetime as _dt
import importlib.util
import json
import pathlib
import sys
import time
from typing import Any, Dict, List

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import action_risk as ar  # noqa: E402
from common import timeline as tl  # noqa: E402
from common.env_profile.schema import EnvFingerprint, EnvProfile, KbContext, MonitorLayer, VersionLayer  # noqa: E402
from common.grmp.errors import QueryError  # noqa: E402
from common.triage import (  # noqa: E402
    DispatchBranch, MAX_SUMMARY_BYTES, TIER_STANDARD,
    STOP_BUDGET, STOP_DB_NORMAL, STOP_EXPLAINED, STOP_HEALTH_NO_DRILLDOWN, STOP_NONE, STOP_TIME_BUDGET,
    analyze_lock_chain, analyze_sql_deltas, analyze_time_model, classify_sql_driver, is_maintenance_sql,
    build_dispatch_plan, fanout_max, infer_candidate_branches, triage_concurrency,
    collect_changes, collect_triage, detect_onset_shape, evaluate_stop_rules,
    render_changes_markdown, render_triage_summary,
)


# ---------------------------------------------------------------- helpers

class FakeRunner:
    def __init__(self, responses: Dict[str, Any]):
        self.responses = responses
        self.calls: List[str] = []

    def run(self, script: str, params: Dict[str, Any] = None):
        self.calls.append(script)
        val = self.responses.get(script)
        if callable(val):
            return val(params or {})
        if isinstance(val, Exception):
            raise val
        return list(val or [])


def _write(path: pathlib.Path, content: str) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content.strip() + "\n", encoding="utf-8")
    return path


def _mini_kb(tmp_path: pathlib.Path) -> pathlib.Path:
    kb = tmp_path / "kb"
    _write(kb / "VERSION", "2026.12")
    _write(kb / "kb.yaml", "embeddings: {source: none}\n")
    _write(kb / "cases" / "S1-20251010-DEMOA-空闲事务持锁阻塞.md", """
---
id: S1-20251010-DEMOA-空闲事务持锁阻塞
title: 空闲事务持锁阻塞下单超时
system: DEMOA
occurred_at: 2025-10-10
conclusion: 已确认
source: sources/demo.docx#前言
objects: [orders, LOCK_EVENT]
signals: [锁等待, 空闲事务, 阻塞]
versions: ["7.0"]
dominant_wait_class: LOCK_EVENT
anti_patterns: ["不直接在数据库侧终止业务会话"]
related_runbooks: ["RB-LCK-001"]
---
## 现场
订单表大量锁等待阻塞。
## 判断
空闲事务在事务内调外部接口未提交。
## 处置
联系应用侧排查并重启对应连接池。
""")
    _write(kb / "defects" / "KD-7001.md", """
---
id: KD-7001
type: defect
title: 锁等待监控采样偶发放大
affected_versions: 7.0.0–7.0.1
fixed_in: 7.0.2
vendor_status: 已确认
applies:
  product: openGauss
source: advisory#KD-7001
topics: [lock]
---
## 摘要
7.0.0 下锁等待统计采样放大。
## 现象
锁等待阻塞统计冲高。
## 规避办法
升级到 7.0.2。
""")
    return kb


def _sample_profile() -> EnvProfile:
    return EnvProfile(
        instance_key="demo_inst",
        summary_line="openGauss 7.0.0-RC3（A 兼容，主库，18C/47GB）",
        fingerprint=EnvFingerprint(start_time="2026-12-01 00:00:00", stats_reset="2026-12-01 00:00:00"),
        version_layer=VersionLayer(product="openGauss", major="7.0", patch="7.0.0-RC3", compat_mode="A"),
        monitor_layer=MonitorLayer(baselines={"metrics": {"db_time_ms_per_s": {"p50": 100.0, "p90": 300.0}}}),
        kb_context=KbContext(system="DEMOA"),
    )


# ---------------------------------------------------------------- 1. timeline & reliability (8)

def test_parse_ts_normalizes_utc_and_naive_to_shanghai():
    dt_utc = tl.parse_ts("2026-12-04T02:00:00Z")
    dt_naive = tl.parse_ts("2026-12-04 10:00:00")
    assert dt_utc is not None and dt_naive is not None
    assert tl.format_ts(dt_utc) == "2026-12-04 10:00:00+08:00"
    assert tl.format_ts(dt_naive) == "2026-12-04 10:00:00+08:00"
    assert tl.parse_ts("not-a-date") is None


def test_build_timeline_orders_events_chronologically():
    e2 = tl.make_event("2026-12-04 10:05:00", source="s2", category="symptom", summary="症状拐点")
    e1 = tl.make_event("2026-12-04 09:58:00", source="s1", category="ddl", summary="DDL 变更")
    e3 = tl.make_event("2026-12-04 10:01:00", source="s3", category="blocker", summary="根事务启动")
    ordered = tl.build_timeline([e2, None, e1, e3])
    assert [e.category for e in ordered] == ["ddl", "blocker", "symptom"]


def test_check_causality_valid_when_cause_precedes_symptom():
    chk = tl.check_causality("2026-12-04 10:00:00", "2026-12-04 10:03:00", cause_id="ddl", symptom_id="wait")
    assert chk.valid is True and chk.delta_seconds == 180.0


def test_check_causality_invalid_when_cause_after_symptom():
    chk = tl.check_causality("2026-12-04 10:10:00", "2026-12-04 10:03:00")
    assert chk.valid is False and chk.delta_seconds == -420.0 and "不成立" in chk.reason


def test_check_causality_tolerance_and_missing_ts():
    within = tl.check_causality("2026-12-04 10:03:05", "2026-12-04 10:03:00", tolerance_s=10.0)
    assert within.valid is True
    missing = tl.check_causality("", "2026-12-04 10:03:00")
    assert missing.valid is False and missing.delta_seconds is None


def test_assess_reliability_detects_restart_crossing_window():
    rel = tl.assess_reliability(
        start_time="2026-12-04 10:15:00",
        eval_begin="2026-12-04 10:00:00",
        eval_end="2026-12-04 10:30:00",
    )
    assert rel.crosses_restart is True
    assert any("重启" in w for w in rel.warnings)


def test_assess_reliability_detects_short_stats_age_under_1h():
    rel = tl.assess_reliability(
        stats_reset_at="2026-12-04 10:10:00",
        now=_dt.datetime(2026, 12, 4, 10, 40, 0, tzinfo=tl.TZ_SHANGHAI),
    )
    assert rel.stats_age_hours == 0.5
    assert any("<1 小时" in w for w in rel.warnings)


def test_assess_reliability_warns_low_sampling_coverage():
    rel = tl.assess_reliability(wdr_coverage=1.0, asp_coverage=0.5)
    assert "wdr:100%" in rel.sampling_coverage and "gs_asp:50%" in rel.sampling_coverage
    assert any("覆盖率偏低" in w for w in rel.warnings)


# ---------------------------------------------------------------- 2. action_risk (9)

def test_terminate_session_low_risk_readonly_short_xact():
    r = ar.assess_terminate_session({
        "xact_sec": "40", "write_locks": "0", "held_locks": "2",
        "direct_waiters": "3", "used_mem_mb": "10", "state": "idle in transaction", "usename": "app_ro",
    })
    assert r.level == ar.LEVEL_LOW and r.peer_review_required is False
    assert "3 个直接等待" in " ".join(r.notes)


def test_terminate_session_medium_risk_with_write_locks():
    r = ar.assess_terminate_session({
        "xact_sec": "420", "write_locks": "5", "held_locks": "12",
        "direct_waiters": "15", "used_mem_mb": "64", "usename": "app_rw",
    })
    assert r.level == ar.LEVEL_MEDIUM and "5 个写锁" in r.rollback_cost


def test_terminate_session_high_risk_long_heavy_xact_and_peer_review():
    r = ar.assess_terminate_session({
        "xact_sec": "2400", "write_locks": "80", "held_locks": "120",
        "direct_waiters": "42", "used_mem_mb": "2048", "usename": "batch_user",
    })
    assert r.level == ar.LEVEL_HIGH and r.peer_review_required is True
    assert ar.requires_peer_review("P0", r) is True


def test_terminate_session_system_user_always_high_risk():
    r = ar.assess_terminate_session({"xact_sec": "5", "write_locks": "0", "usename": "rdsRepl"})
    assert r.level == ar.LEVEL_HIGH and r.peer_review_required is True


def test_table_ddl_create_index_concurrently_low_risk_4_lock():
    r = ar.assess_table_ddl("create_index_concurrently", {
        "table_name": "orders", "total_bytes": str(200 * 1024 * 1024), "index_cnt": "3", "fk_in_cnt": "0", "fk_out_cnt": "1",
    })
    assert r.level == ar.LEVEL_LOW and "4 级锁" in r.lock_level and "INVALID" in r.rollback_cost


def test_table_ddl_normal_create_index_large_table_high_risk_5_lock():
    r = ar.assess_table_ddl("create_index", {
        "table_name": "orders", "total_bytes": str(2 * 1024 * 1024 * 1024), "index_cnt": "4",
    }, has_standby=True)
    assert r.level == ar.LEVEL_HIGH and "5 级锁" in r.lock_level
    assert any("CONCURRENTLY" in n for n in r.notes)
    assert "主备" in r.replication_impact and "WAL" in r.replication_impact


def test_table_ddl_vacuum_full_and_alter_table_high_risk_8_lock_with_standby_wal():
    r_vf = ar.assess_table_ddl("vacuum_full", {"table_name": "big_tbl", "total_bytes": str(800 * 1024 * 1024)}, has_standby=True)
    r_alt = ar.assess_table_ddl("alter_table", {"table_name": "big_tbl", "total_bytes": str(100 * 1024 * 1024)})
    assert r_vf.level == ar.LEVEL_HIGH and "8 级锁" in r_vf.lock_level
    assert r_alt.level == ar.LEVEL_HIGH and "8 级锁" in r_alt.lock_level


def test_table_ddl_analyze_low_risk_and_fk_notes():
    r = ar.assess_table_ddl("analyze", {
        "table_name": "orders", "total_bytes": str(500 * 1024 * 1024), "fk_in_cnt": "2", "fk_out_cnt": "1",
    })
    assert r.level == ar.LEVEL_LOW and "实测" in r.est_duration and "<5 秒" not in r.est_duration
    assert any("外键" in n for n in r.notes)


def test_guc_change_session_vs_sighup_vs_postmaster_and_requires_peer_review():
    r_sess = ar.assess_guc_change("work_mem", scope="session")
    r_reload = ar.assess_guc_change("autovacuum_naptime", context="sighup", scope="global")
    r_restart = ar.assess_guc_change("shared_buffers", context="postmaster", scope="global")
    assert r_sess.level == ar.LEVEL_LOW and ar.requires_peer_review("P0", r_sess) is False
    assert r_reload.level == ar.LEVEL_MEDIUM
    assert r_restart.level == ar.LEVEL_HIGH and ar.requires_peer_review("P0", r_restart) is True


# ---------------------------------------------------------------- 3. time_model (6)

def test_time_model_ignores_700_srt_rows_and_status_waits():
    it_rows = [
        {"stat_name": "DB_TIME", "delta_us": "10000000"},
        {"stat_name": "CPU_TIME", "delta_us": "2000000"},
        {"stat_name": "DATA_IO_TIME", "delta_us": "500000"},
        {"stat_name": "SRT1_Q", "delta_us": "8000000"},
        {"stat_name": "SRT14_HARD_PARSE", "delta_us": "3000000"},
    ]
    ev_rows = [
        {"wait_class": "STATUS", "event": "wait cmd", "wait_us": "999999999", "waits": "9999"},
        {"wait_class": "LOCK_EVENT", "event": "transactionid", "wait_us": "7200000", "waits": "42"},
    ]
    tm = analyze_time_model(it_rows, ev_rows)
    assert tm.ignored_srt_rows == 2
    assert tm.dominant_wait_class == "LOCK_EVENT" and tm.dominant_pct == 72.0
    assert tm.db_time_ms == 10000.0 and len(tm.top_events) == 1


def test_time_model_flags_negative_delta_as_crosses_restart():
    tm = analyze_time_model([{"stat_name": "DB_TIME", "delta_us": "-5000"}])
    assert tm.counters_decreased is True and tm.crosses_restart is False


def test_detect_onset_shape_sudden_jump():
    pts = [("10:00", 100.0), ("10:10", 110.0), ("10:20", 105.0), ("10:30", 980.0), ("10:40", 920.0)]
    shape, onset_ts, ratio = detect_onset_shape(pts)
    assert shape == "sudden" and onset_ts == "10:30" and ratio > 8.0


def test_detect_onset_shape_gradual_climb():
    pts = [("10:00", 100.0), ("10:10", 180.0), ("10:20", 300.0), ("10:30", 460.0), ("10:40", 650.0)]
    shape, onset_ts, _ = detect_onset_shape(pts)
    assert shape == "gradual" and onset_ts == "10:00"


def test_detect_onset_shape_periodic_peaks():
    pts = [
        ("09:00", 100.0), ("09:10", 600.0), ("09:20", 110.0),
        ("09:30", 105.0), ("09:40", 620.0), ("09:50", 100.0),
    ]
    shape, onset_ts, _ = detect_onset_shape(pts)
    assert shape == "periodic" and onset_ts == "09:10"


def test_detect_onset_shape_steady_and_db_normal_signal():
    pts = [("10:00", 100.0), ("10:10", 105.0), ("10:20", 108.0), ("10:30", 102.0)]
    shape, _, _ = detect_onset_shape(pts)
    assert shape == "steady"
    tm = analyze_time_model(
        [{"stat_name": "DB_TIME", "delta_us": "3000000"}], [], window_seconds=600.0, baseline_db_ms_per_s=100.0,
    )
    assert tm.db_normal_signal is True


# ---------------------------------------------------------------- 4. sql_delta (5)

def test_classify_sql_driver_all_five_modes():
    assert classify_sql_driver(100, 0, 10.0, 0.0)[0] == "new_sql"
    assert classify_sql_driver(500, 100, 10.0, 10.0)[0] == "calls_surge"
    assert classify_sql_driver(100, 100, 50.0, 10.0)[0] == "per_call_slower"
    assert classify_sql_driver(400, 100, 40.0, 10.0)[0] == "both"
    assert classify_sql_driver(120, 100, 12.0, 10.0)[0] == "stable"


def test_sql_delta_strips_maintenance_from_business_share():
    rows = [
        {"sql_id": "99", "cur_calls": "1", "base_calls": "0", "cur_db_ms": "90000", "base_db_ms": "0",
         "delta_db_ms": "90000", "cur_avg_ms": "90000", "base_avg_ms": "0", "query_sample": "VACUUM ANALYZE big_tbl"},
        {"sql_id": "10", "cur_calls": "500", "base_calls": "100", "cur_db_ms": "20000", "base_db_ms": "4000",
         "delta_db_ms": "16000", "cur_avg_ms": "40", "base_avg_ms": "40", "query_sample": "SELECT * FROM orders WHERE id=$1"},
    ]
    out = analyze_sql_deltas(compare_rows=rows)
    assert out[0].sql_id == "10" and out[0].delta_share_pct == 100.0 and out[0].is_maintenance is False
    assert out[1].sql_id == "99" and out[1].is_maintenance is True and out[1].delta_share_pct == 0.0
    assert is_maintenance_sql("CREATE UNIQUE INDEX idx_a ON t(a)") is True


def test_sql_delta_merges_plan_drift_and_first_seen():
    cmp_rows = [{"sql_id": "777", "cur_calls": "50", "base_calls": "50", "cur_db_ms": "50000",
                 "base_db_ms": "5000", "delta_db_ms": "45000", "cur_avg_ms": "1000", "base_avg_ms": "100",
                 "query_sample": "UPDATE orders SET status='done'"}]
    drift_rows = [{"unique_query_id": "777", "distinct_plans": "3", "first_seen": "2026-12-04 10:02:00"}]
    out = analyze_sql_deltas(compare_rows=cmp_rows, plan_drift_rows=drift_rows)
    assert out[0].plan_drifted is True and out[0].distinct_plans == 3
    assert out[0].driver == "per_call_slower" and out[0].first_seen == "2026-12-04 10:02:00"


def test_sql_delta_fallback_to_top_sql_without_baseline():
    top_rows = [{"unique_sql_id": "555", "query": "SELECT * FROM acct", "calls": "200", "total_sec": "12.5", "avg_ms": "62.5"}]
    out = analyze_sql_deltas(top_sql_rows=top_rows)
    assert len(out) == 1 and out[0].sql_id == "555" and out[0].delta_share_pct == 100.0


def test_sql_delta_handles_empty_inputs_cleanly():
    assert analyze_sql_deltas() == ()


# ---------------------------------------------------------------- 5. budget & stop rules (5)

def test_stop_rule_explained_above_70_pct():
    st = evaluate_stop_rules(top_cause_share_pct=78.5, top_cause_confirmed=True, dominant_wait_class="LOCK_EVENT")
    assert st.should_stop is True and st.code == STOP_EXPLAINED


def test_stop_rule_db_normal():
    st = evaluate_stop_rules(db_normal_signal=True)
    assert st.should_stop is True and st.code == STOP_DB_NORMAL


def test_stop_rule_150s_time_deadline():
    """v1.6.1:标准诊断属分析类问题,上限 180 秒、150 秒截止渲染;45 秒不再截止。"""
    assert evaluate_stop_rules(tier=TIER_STANDARD, elapsed_s=45.5, steps_used=1).code != STOP_TIME_BUDGET
    st = evaluate_stop_rules(tier=TIER_STANDARD, elapsed_s=150.5, steps_used=1)
    assert st.should_stop is True and st.code == STOP_TIME_BUDGET


def test_stop_rule_health_no_drilldown_and_step_budget():
    st_h = evaluate_stop_rules(mode="health")
    assert st_h.should_stop is True and st_h.code == STOP_HEALTH_NO_DRILLDOWN
    st_b = evaluate_stop_rules(tier=TIER_STANDARD, steps_used=3, elapsed_s=10.0)
    assert st_b.should_stop is True and st_b.code == STOP_BUDGET


def test_stop_rule_continue_when_unexplained_within_budget():
    st = evaluate_stop_rules(tier=TIER_STANDARD, top_cause_share_pct=45.0, top_cause_confirmed=False, steps_used=1, elapsed_s=5.0)
    assert st.should_stop is False and st.code == STOP_NONE


# ---------------------------------------------------------------- 6. dispatch single/fanout (7)

def _mk_branch(bid: str, est: float, prio: int) -> DispatchBranch:
    return DispatchBranch(id=bid, hypothesis=f"假设{bid}", skill=f"gaussdb-{bid.lower()}",
                          command=f"$GSDB_SKILLS_DIR/gaussdb-{bid.lower()}/scripts/x.py",
                          args=(), question=f"问题{bid}", est_seconds=est, priority=prio)


def test_dispatch_fanout_when_multi_independent_branches_over_40s():
    branches = [_mk_branch("B1", 18.0, 1), _mk_branch("B2", 16.0, 2), _mk_branch("B3", 15.0, 3), _mk_branch("B4", 14.0, 4)]
    plan = build_dispatch_plan(intent="diagnose", candidates=branches, env={"GSDB_FANOUT_MAX": "3"})
    assert plan.mode == "fanout"
    assert [b.id for b in plan.branches] == ["B1", "B2", "B3"]
    assert plan.serial_est_s == 49.0 and plan.parallel_est_s == 30.0
    assert plan.render_deadline_s == 150.0 and plan.hard_limit_s == 180.0 and plan.branch_timeout_s == 60.0
    assert plan.fallback_branch is not None and plan.fallback_branch.id == "B1"


def test_dispatch_single_when_fanout_max_zero():
    branches = [_mk_branch("B1", 25.0, 1), _mk_branch("B2", 25.0, 2)]
    plan = build_dispatch_plan(intent="diagnose", candidates=branches, env={"GSDB_FANOUT_MAX": "0"})
    assert plan.mode == "single" and plan.max_parallel == 0
    assert len(plan.branches) == 1 and plan.branches[0].id == "B1"


@pytest.mark.parametrize("intent", ["info", "followup", "qa", "health_clean", "emergency", "recheck"])
def test_dispatch_single_for_short_intents_info_qa_followup(intent):
    branches = [_mk_branch("B1", 25.0, 1), _mk_branch("B2", 25.0, 2)]
    plan = build_dispatch_plan(intent=intent, candidates=branches)
    assert plan.mode == "single" and plan.branches == ()


def test_dispatch_single_when_stop_explained_or_db_normal():
    branches = [_mk_branch("B1", 25.0, 1), _mk_branch("B2", 25.0, 2)]
    p1 = build_dispatch_plan(stop=evaluate_stop_rules(top_cause_share_pct=85.0, top_cause_confirmed=True), candidates=branches)
    p2 = build_dispatch_plan(stop=evaluate_stop_rules(db_normal_signal=True), candidates=branches)
    assert p1.mode == "single" and p2.mode == "single"


def test_dispatch_single_when_serial_est_under_40s_or_single_branch():
    p_fast = build_dispatch_plan(candidates=[_mk_branch("B1", 15.0, 1), _mk_branch("B2", 20.0, 2)])
    p_one = build_dispatch_plan(candidates=[_mk_branch("B1", 50.0, 1)])
    assert p_fast.mode == "single" and p_one.mode == "single"


def test_dispatch_wdr_infers_three_independent_branches():
    cands = infer_candidate_branches(session_handle="abc123", top_sql_ids=("9988",), wdr_requested=True,
                                     has_kb_precedent=True)
    plan = build_dispatch_plan(intent="diagnose", candidates=cands)
    assert len(cands) == 3 and plan.mode == "fanout"
    assert [b.id for b in plan.branches] == ["B_WDR_LOAD", "B_WDR_SQL", "B_KB_NORM"]


def test_dispatch_wdr_with_existing_sql_and_no_precedent_runs_only_those_two_skills():
    candidates = infer_candidate_branches(session_handle="abc123", top_sql_ids=("9988",), wdr_requested=True)
    plan = build_dispatch_plan(intent="diagnose", candidates=candidates)
    assert plan.mode == "fanout" and plan.serial_est_s == 44
    assert [(b.id, b.skill, b.args) for b in plan.branches] == [
        ("B_WDR_LOAD", "gaussdb-wdr", ("snaps", "--session", "abc123")),
        ("B_WDR_SQL", "gaussdb-sqltune", ("--session", "abc123", "9988")),
    ]


def test_dispatch_fanout_max_clamps_invalid_and_upper_bound():
    assert fanout_max({}) == 3
    assert fanout_max({"GSDB_FANOUT_MAX": "bad"}) == 3
    assert fanout_max({"GSDB_FANOUT_MAX": "99"}) == 6
    assert fanout_max({"GSDB_FANOUT_MAX": "-2"}) == 0


# ---------------------------------------------------------------- 7. pack, summary, changes, CLI (8)

def test_lock_chain_finds_root_waiters_and_detects_deadlock_cycle():
    lk = analyze_lock_chain(
        [{"sessionid": "2", "block_sessionid": "1"}, {"sessionid": "3", "block_sessionid": "2"}],
        [{"pid": "1001", "state": "idle in transaction", "xact_age_s": "120.0", "query": "UPDATE orders SET status='X'"}],
        pair_rows=[{
            "holder_pid": "1001", "holder_sessionid": "1", "holder_app": "order-svc",
            "holder_state": "idle in transaction", "holder_xact_age_s": "120.0",
            "waiter_pid": "2001", "waiter_sessionid": "2", "waiter_wait_s": "15.0",
        }],
    )
    assert lk.has_cycle is False and lk.total_waiters == 2
    assert lk.root_sessions[0]["pid"] == "1001" and lk.root_sessions[0]["waiters"] == 2
    assert lk.root_sessions[0]["app_name"] == "order-svc"

    cyc = analyze_lock_chain([{"sessionid": "10", "block_sessionid": "20"}, {"sessionid": "20", "block_sessionid": "10"}])
    assert cyc.has_cycle is True


def test_collect_triage_concurrent_with_parallel_kb_and_detail_persist(tmp_path):
    kb = _mini_kb(tmp_path)
    runner = FakeRunner({
        "waitevent.instance_time": [{"stat_name": "DB_TIME", "delta_us": "10000000"}, {"stat_name": "CPU_TIME", "delta_us": "1500000"}],
        "waitevent.events": [{"wait_class": "LOCK_EVENT", "event": "transactionid", "wait_us": "8200000", "waits": "42"}],
        "env.wdr_load_series": [
            {"snapshot_id": "1", "end_ts": "2026-12-04 09:40:00", "db_time": "1000"},
            {"snapshot_id": "2", "end_ts": "2026-12-04 09:50:00", "db_time": "2000"},
            {"snapshot_id": "3", "end_ts": "2026-12-04 10:00:00", "db_time": "3050"},
            {"snapshot_id": "4", "end_ts": "2026-12-04 10:10:00", "db_time": "13050"},
        ],
        "lockwait.chain": [{"sessionid": "200", "block_sessionid": "100"}, {"sessionid": "201", "block_sessionid": "100"}],
        "lockwait.pairs": [
            {"holder_pid": "100", "holder_sessionid": "100", "holder_app": "order-svc",
             "holder_state": "idle in transaction", "holder_xact_age_s": "120.0",
             "waiter_pid": "200", "waiter_sessionid": "200", "waiter_wait_s": "18.0"},
        ],
        "health.long_xact": [{"pid": "100", "state": "idle in transaction", "xact_age_s": "120.0"}],
        "topsql.top_sql": [{"unique_sql_id": "4242", "query": "UPDATE orders SET status='ok'", "calls": "300", "total_sec": "8.0", "avg_ms": "26.6"}],
        "env.fingerprint": [{"start_time": "2026-12-01 00:00:00", "stats_reset": "2026-12-01 00:00:00"}],
        "change.recent_ddl": [],
        "change.recent_stats": [],
        "change.config_diff": [],
    })
    pack = collect_triage(
        runner, query_text="锁等待 空闲事务 阻塞", env_profile=_sample_profile(),
        kb_dir=kb, begin_snap=1, end_snap=4, detail_dir=tmp_path / "details",
    )
    assert pack.time_model.dominant_wait_class == "LOCK_EVENT" and pack.time_model.onset_shape == "sudden"
    # 窗口主等待类已知，当前锁链不能证明该持锁者在过去的快照窗口中阻塞了业务。
    assert not pack.stop_decision.should_stop and not pack.candidate_causes
    assert pack.dispatch_plan is not None and pack.dispatch_plan.mode == "single"
    branch, = pack.dispatch_plan.branches
    assert branch.id == "B_LOCK" and "--from" in branch.args and "--to" in branch.args
    assert pack.kb_hits["precedents"] and pack.kb_hits["precedents"][0]["id"] == "S1-20251010-DEMOA-空闲事务持锁阻塞"
    assert pack.kb_hits["defects"] and pack.kb_hits["defects"][0]["id"] == "KD-7001"
    assert pathlib.Path(pack.detail_file).is_file()
    summary = render_triage_summary(pack)
    assert len(summary.encode("utf-8")) <= MAX_SUMMARY_BYTES
    assert "[E1]" in summary and "调度计划：mode=single" in summary


def test_collect_triage_degrades_cleanly_on_single_item_timeout_and_query_error(tmp_path):
    def _slow(_p):
        time.sleep(1.5)
        return []

    runner = FakeRunner({
        "lockwait.chain": _slow,
        "health.long_xact": QueryError("权限不足"),
        "topsql.top_sql": [{"unique_sql_id": "88", "query": "SELECT 1 FROM orders", "calls": "10", "total_sec": "2.0", "avg_ms": "200"}],
        "env.fingerprint": [{"start_time": "2026-12-01 00:00:00", "stats_reset": "2026-12-01 00:00:00"}],
        "change.recent_ddl": [],
        "change.recent_stats": [],
    })
    t0 = time.monotonic()
    pack = collect_triage(runner, env_profile=_sample_profile(), kb_dir=tmp_path / "no-kb",
                          detail_dir=tmp_path / "details", timeout_s=0.25)
    assert (time.monotonic() - t0) < 1.2, "单项超时必须立即降级,不得阻塞等待卡住线程"
    assert any("超时" in s for s in pack.skipped_items)
    assert any("权限不足" in s for s in pack.skipped_items)
    assert pack.sql_deltas and pack.sql_deltas[0].sql_id == "88"


def test_collect_triage_triggers_fanout_on_multi_symptom_unexplained_case(tmp_path):
    runner = FakeRunner({
        "waitevent.instance_time": [{"stat_name": "DB_TIME", "delta_us": "10000000"}, {"stat_name": "CPU_TIME", "delta_us": "4200000"}],
        "waitevent.events": [{"wait_class": "LOCK_EVENT", "event": "relation", "wait_us": "4800000", "waits": "30"}],
        "lockwait.chain": [{"sessionid": "2", "block_sessionid": "1"}],
        "lockwait.pairs": [{"holder_pid": "1", "holder_sessionid": "1", "holder_app": "svc", "holder_state": "active", "waiter_pid": "2", "waiter_sessionid": "2", "waiter_wait_s": "5.0"}],
        "health.long_xact": [{"pid": "1", "state": "active", "xact_age_s": "12.0"}],
        "topsql.top_sql": [{"unique_sql_id": "777", "query": "SELECT * FROM orders", "calls": "500", "total_sec": "4.5", "avg_ms": "9.0"}],
        "env.fingerprint": [{"start_time": "2026-12-01 00:00:00", "stats_reset": "2026-12-01 00:00:00"}],
        "change.recent_ddl": [{"object_type": "r", "schema_name": "app", "object_name": "orders", "mtime": "2026-12-04 09:50:00", "creator": "dba"}],
        "change.recent_stats": [],
        "change.config_diff": [],
    })
    pack = collect_triage(
        runner, env_profile=_sample_profile(), session_handle="demo99",
        kb_dir=tmp_path / "no-kb", begin_snap=1, end_snap=2, detail_dir=tmp_path / "details",
    )
    assert pack.stop_decision.should_stop is False
    assert pack.dispatch_plan is not None and pack.dispatch_plan.mode == "fanout"
    assert len(pack.dispatch_plan.branches) == 3
    summary = render_triage_summary(pack)
    assert "调度计划：mode=fanout" in summary and len(summary.encode("utf-8")) <= MAX_SUMMARY_BYTES


def test_summary_hard_caps_stdout_within_2kb_under_huge_payload(tmp_path):
    runner = FakeRunner({
        "lockwait.chain": [],
        "health.long_xact": [],
        "topsql.top_sql": [{"unique_sql_id": "9" * 60, "query": "SELECT " + "x" * 200, "calls": "999", "total_sec": "99.9", "avg_ms": "100"}],
        "env.fingerprint": [{"start_time": "2026-12-04 10:55:00", "stats_reset": "2026-12-04 10:55:00"}],
        "change.recent_ddl": [{"object_type": "r", "schema_name": "app", "object_name": "tbl_" + str(i), "mtime": "2026-12-04 10:00:00"} for i in range(40)],
        "change.recent_stats": [],
    })
    pack = collect_triage(runner, env_profile=_sample_profile(), kb_dir=tmp_path / "no-kb",
                          detail_dir=tmp_path / "details", wdr_requested=True)
    text = render_triage_summary(pack, max_bytes=1024)
    assert len(text.encode("utf-8")) <= 1024


def test_changes_collect_and_render_summary_cap_1_5kb_vs_detail():
    runner = FakeRunner({
        "env.fingerprint": [{"start_time": "2026-12-01 00:00:00", "stats_reset": "2026-12-01 00:00:00"}],
        "change.recent_ddl": [
            {"object_type": "r", "schema_name": "app", "object_name": f"orders_part_{i:02d}",
             "creator": "release_bot", "ctime": "2026-12-04 08:00:00", "mtime": "2026-12-04 09:00:00"}
            for i in range(30)
        ],
        "change.recent_stats": [
            {"schema_name": "app", "table_name": "orders", "n_live_tup": "100000", "n_dead_tup": "500",
             "last_analyze": "2026-12-04 09:10:00"}
        ],
        "change.config_diff": [
            {"param_name": "work_mem", "old_val": "64MB", "new_val": "16MB", "unit": "", "context": "user"}
        ],
    })
    rep = collect_changes(runner, hours=24, begin_snap=10, end_snap=12)
    assert rep.has_changes is True and len(rep.ddl_items) == 30 and len(rep.config_diffs) == 1
    md_summary = render_changes_markdown(rep, detail=False)
    md_detail = render_changes_markdown(rep, detail=True)
    assert len(md_summary.encode("utf-8")) <= 1536
    assert "orders_part_29" in md_detail and "work_mem" in md_detail


def test_changes_cli_json_and_md_output(monkeypatch, capsys):
    script = _ROOT / "skills" / "gaussdb-changes" / "scripts" / "changes.py"
    spec = importlib.util.spec_from_file_location("wp4_changes_cli", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    fake = FakeRunner({
        "env.fingerprint": [{"start_time": "2026-12-01 00:00:00", "stats_reset": "2026-12-01 00:00:00"}],
        "change.recent_ddl": [{"object_type": "i", "schema_name": "app", "object_name": "idx_orders_dt",
                               "creator": "dba", "mtime": "2026-12-04 09:30:00"}],
        "change.recent_stats": [],
    })
    conn = mod.config.Connection(name="demo", type="opengauss", host="demo", port=5432, database="inventory", user="")
    profile = EnvProfile(instance_key=mod.instance_key_for(conn), built_at=_dt.datetime.now().isoformat(),
                         summary_line="demo｜openGauss 7.0.0-RC3，主库")
    monkeypatch.setattr(mod.config, "resolve", lambda _c: conn)
    monkeypatch.setattr(mod.access, "runner_for", lambda _c, **_kw: fake)
    monkeypatch.setattr(mod, "load_profile", lambda key: profile if key == profile.instance_key else None)
    monkeypatch.setenv("GSDB_ENV_QUESTION", "demo 实例 inventory 库近期有哪些变更？")
    rc = mod.main(["--hours", "12", "--format", "json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["hours"] == 12 and payload["ddl_count"] == 1
    assert all(fact in payload["environment"] for fact in ("demo", "inventory", "7.0.0-RC3", "主库"))
    assert any("DDL 对象目录" in event["summary"] for event in payload["timeline"])

    rc2 = mod.main(["--hours", "12", "--detail"])
    text = capsys.readouterr().out
    assert rc2 == 0 and "`app.idx_orders_dt`" in text
    assert payload["environment"] in text.splitlines()[0]
    assert "均晚于实例启动和统计重置" in text
    assert "DDL 审计或已执行的变更单" in text


def test_triage_concurrency_env_clamping():
    assert triage_concurrency({}) == 3
    assert triage_concurrency({"GSDB_TRIAGE_CONCURRENCY": "invalid"}) == 3
    assert triage_concurrency({"GSDB_TRIAGE_CONCURRENCY": "0"}) == 1
    assert triage_concurrency({"GSDB_TRIAGE_CONCURRENCY": "20"}) == 6


# ---------------------------------------------------------------- 8. RULINGS 第八节 #2/#5 回归单测

def test_realtime_single_blocking_chain_derives_lock_model_and_single_plan(tmp_path):
    """RULINGS 第八节 #2：无 WDR 快照但有单一明确阻塞链且无冲突信号时，得出 LOCK_EVENT + STOP_EXPLAINED + mode=single。"""
    now_str = _dt.datetime.now(tl.TZ_SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
    runner = FakeRunner({
        "emergency.snapshot_capture": [
            {"sessionid": "200", "state": "active", "block_sessionid": "100", "client_connection": 1},
            {"sessionid": "100", "state": "idle in transaction", "client_connection": 1},
            {"sessionid": "101", "state": "active", "client_connection": 0},
        ],
        "lockwait.chain": [{"sessionid": "200", "block_sessionid": "100"}],
        "lockwait.pairs": [{
            "holder_pid": "100", "holder_sessionid": "100", "holder_app": "order-api",
            "holder_state": "idle in transaction", "holder_xact_age_s": "18.5",
            "holder_query": "update app.orders set status = 'LOCKED' where id = 42",
            "waiter_pid": "200", "waiter_sessionid": "200", "waiter_wait_s": "16.0",
        }],
        "health.long_xact": [{
            "pid": "100", "state": "idle in transaction", "xact_age_s": "18.5",
            "query": "update app.orders set status = 'LOCKED' where id = 42",
        }],
        "topsql.top_sql": [{"unique_sql_id": "18485", "query": "select count(*) from app.orders", "calls": "10", "total_sec": "0.03", "avg_ms": "3.0"}],
        # 刚启动初始化建表(<0.5h)不应视为运行期变更冲突
        "env.fingerprint": [{"start_time": now_str, "stats_reset": now_str}],
        "change.recent_ddl": [{"object_type": "r", "schema_name": "app", "object_name": "orders", "mtime": now_str}],
        "change.recent_stats": [],
    })
    pack = collect_triage(
        runner, query_text="更新卡住", env_profile=_sample_profile(),
        kb_dir=tmp_path / "no-kb", detail_dir=tmp_path / "details",
    )
    assert pack.time_model.dominant_wait_class == "LOCK_EVENT"
    assert pack.time_model.dominant_pct == 100.0
    assert pack.time_model.onset_shape == "unknown"
    assert pack.time_model.db_time_ms is None and pack.time_model.lock_wait_ms is None
    assert pack.stop_decision.should_stop is True
    assert pack.stop_decision.code == STOP_EXPLAINED
    assert pack.dispatch_plan is not None and pack.dispatch_plan.mode == "single"


def test_realtime_blocking_with_multi_branch_conflict_clues_gives_fanout(tmp_path):
    """RULINGS 第八节 #2：存在多分支互证线索（运行期近期 DDL 或上线变更互证、多根/死锁）时给 mode=fanout。"""
    now_str = _dt.datetime.now(tl.TZ_SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
    # 场景 A：刚启动库中存在近期 DDL 且用户明确要求上线/近期变更互证（对齐 G13）
    runner_a = FakeRunner({
        "lockwait.chain": [{"sessionid": "200", "block_sessionid": "100"}],
        "lockwait.pairs": [{"holder_pid": "100", "holder_sessionid": "100", "holder_app": "order-api", "holder_state": "idle in transaction", "holder_xact_age_s": "15.0", "waiter_pid": "200", "waiter_sessionid": "200", "waiter_wait_s": "12.0"}],
        "health.long_xact": [{"pid": "100", "state": "idle in transaction", "xact_age_s": "15.0"}],
        "topsql.top_sql": [{"unique_sql_id": "1167", "query": "update app.orders set status='PAID' where id=42", "calls": "20", "total_sec": "0.5", "avg_ms": "25.0"}],
        "env.fingerprint": [{"start_time": now_str, "stats_reset": now_str}],
        "change.recent_ddl": [{"object_type": "r", "schema_name": "app", "object_name": "orders_audit", "mtime": now_str}],
        "change.recent_stats": [],
    })
    pack_a = collect_triage(
        runner_a, query_text="上线后更新卡顿 锁阻塞 近期变更", env_profile=_sample_profile(),
        kb_dir=tmp_path / "no-kb", detail_dir=tmp_path / "details",
    )
    assert pack_a.time_model.dominant_wait_class == "LOCK_EVENT"
    assert pack_a.stop_decision.should_stop is False
    assert pack_a.dispatch_plan is not None and pack_a.dispatch_plan.mode == "fanout"
    assert {"B_LOCK", "B_CHANGE"} <= {b.id for b in pack_a.dispatch_plan.branches}

    # 场景 B：长稳运行实例（启动于多天前）在运行期出现近期 DDL 变更，即便用户未提变更字眼也触发并行互证
    runner_b = FakeRunner({
        "lockwait.chain": [{"sessionid": "200", "block_sessionid": "100"}],
        "lockwait.pairs": [{"holder_pid": "100", "holder_sessionid": "100", "holder_app": "order-api", "holder_state": "idle in transaction", "holder_xact_age_s": "12.0", "waiter_pid": "200", "waiter_sessionid": "200", "waiter_wait_s": "10.0"}],
        "health.long_xact": [{"pid": "100", "state": "idle in transaction", "xact_age_s": "12.0"}],
        "topsql.top_sql": [{"unique_sql_id": "2222", "query": "update app.orders set status='PAID'", "calls": "30", "total_sec": "1.2", "avg_ms": "40.0"}],
        "env.fingerprint": [{"start_time": "2026-11-20 00:00:00", "stats_reset": "2026-11-20 00:00:00"}],
        "change.recent_ddl": [{"object_type": "i", "schema_name": "app", "object_name": "idx_orders_new", "mtime": now_str}],
        "change.recent_stats": [],
    })
    pack_b = collect_triage(
        runner_b, query_text="订单更新变慢", env_profile=_sample_profile(),
        kb_dir=tmp_path / "no-kb", detail_dir=tmp_path / "details",
    )
    assert pack_b.stop_decision.should_stop is False
    assert pack_b.dispatch_plan is not None and pack_b.dispatch_plan.mode == "fanout"

    # 场景 C：死锁环属于复杂锁冲突，不应提前 STOP_EXPLAINED
    runner_c = FakeRunner({
        "lockwait.chain": [{"sessionid": "10", "block_sessionid": "20"}, {"sessionid": "20", "block_sessionid": "10"}],
        "health.long_xact": [],
        "topsql.top_sql": [{"unique_sql_id": "3333", "query": "update app.orders set status='X'", "calls": "10", "total_sec": "1.0", "avg_ms": "100.0"}],
        "env.fingerprint": [{"start_time": "2026-11-20 00:00:00", "stats_reset": "2026-11-20 00:00:00"}],
        "change.recent_ddl": [{"object_type": "r", "schema_name": "app", "object_name": "orders", "mtime": now_str}],
        "change.recent_stats": [],
    })
    pack_c = collect_triage(
        runner_c, query_text="更新卡住", env_profile=_sample_profile(),
        kb_dir=tmp_path / "no-kb", detail_dir=tmp_path / "details",
    )
    assert pack_c.time_model.dominant_wait_class == "LOCK_EVENT"
    assert pack_c.stop_decision.should_stop is False
    assert pack_c.dispatch_plan is not None and pack_c.dispatch_plan.mode == "fanout"


def test_triage_short_query_recalls_similar_precedent_via_evidence_features(tmp_path):
    """RULINGS 第八节 #5：不改案例加关键词，用户仅说短词「锁阻塞」时仍通过证据特征带出相似先例且不误召无关案例。"""
    kb = tmp_path / "kb_g06"
    _write(kb / "VERSION", "2026.12")
    _write(kb / "kb.yaml", "embeddings: {source: none}\n")
    # 原样复刻 G06 案例（无额外 keywords / signals 字段）
    _write(kb / "cases" / "S2-20250120-DEMOA-空闲事务持锁阻塞.md", """
---
id: S2-20250120-DEMOA-空闲事务持锁阻塞
title: 空闲事务持锁阻塞订单更新
system: DEMOA
occurred_at: "2025-01-20"
conclusion: 已确认
source: 演示案例
versions: ["5.0.*", "505.*"]
dominant_wait_class: LOCK_EVENT
onset_shape: sudden
anti_patterns:
  - "禁止首选直接断开数据库会话"
---
## 现场
order-api 空闲事务持有行锁导致下游批量更新排队。
## 判断
应用在事务边界内调用外部接口超时未提交。
## 处置
优先联系应用侧释放连接池。
""")
    # 无关干扰案例（WAL 写放大，不同等待类）不应被误召回
    _write(kb / "cases" / "S1-20250314-DEMOB-高频小事务WAL写放大.md", """
---
id: S1-20250314-DEMOB-高频小事务WAL写放大
title: 高频小事务逐条提交引发 WAL 写入放大
system: DEMOB
occurred_at: "2025-03-14"
conclusion: 已确认
source: 演示案例
versions: ["5.0.*", "505.*"]
dominant_wait_class: IO_EVENT
onset_shape: gradual
---
## 现场
批处理逐条写入并立即提交触发 WAL 同步刷盘。
""")

    prof_503 = EnvProfile(
        instance_key="api-10-0-0-9__postgres",
        summary_line="openGauss 5.0.3（PG 兼容，主库）",
        fingerprint=EnvFingerprint(start_time="2026-12-04 10:00:00", stats_reset="2026-12-04 10:00:00"),
        version_layer=VersionLayer(product="openGauss", major="5.0", patch="5.0.3", compat_mode="PG"),
        kb_context=KbContext(system="DEMOA"),
    )
    now_str = _dt.datetime.now(tl.TZ_SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
    runner = FakeRunner({
        "lockwait.chain": [{"sessionid": "201", "block_sessionid": "101"}],
        "lockwait.pairs": [{
            "holder_pid": "101", "holder_sessionid": "101", "holder_app": "settle-worker",
            "holder_state": "active", "holder_xact_age_s": "22.0",
            "holder_query": "update app.orders set status = 'SETTLING' where id = 42",
            "waiter_pid": "201", "waiter_sessionid": "201", "waiter_wait_s": "19.0",
        }],
        "health.long_xact": [{
            "pid": "101", "state": "active", "xact_age_s": "22.0",
            "query": "update app.orders set status = 'SETTLING' where id = 42",
        }],
        "topsql.top_sql": [{"unique_sql_id": "9001", "query": "update app.orders set status='SETTLING'", "calls": "5", "total_sec": "0.02", "avg_ms": "4.0"}],
        "env.fingerprint": [{"start_time": now_str, "stats_reset": now_str}],
        "change.recent_ddl": [],
        "change.recent_stats": [],
    })
    pack = collect_triage(
        runner, query_text="锁阻塞", env_profile=prof_503,
        kb_dir=kb, detail_dir=tmp_path / "details",
    )
    ids = [p["id"] for p in pack.kb_hits["precedents"]]
    assert "S2-20250120-DEMOA-空闲事务持锁阻塞" in ids
    assert "S1-20250314-DEMOB-高频小事务WAL写放大" not in ids
    summary = render_triage_summary(pack)
    assert "S2-20250120-DEMOA-空闲事务持锁阻塞" in summary
    assert "知识库前置：" in summary
