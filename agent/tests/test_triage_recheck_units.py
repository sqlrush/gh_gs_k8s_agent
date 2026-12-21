"""首诊的窗口计量、截止时间、独立分支与实测候选选择。"""
import json
import datetime as dt
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from common.evidence.brief_prose import APPROVAL_TEXT
from common.evidence.ledger import EvidenceItem
from common.triage import assessment, budget, compare, dispatch, pack, summary
from common.triage.candidates import action_candidates, candidate_causes


def _compare(current, baseline):
    return compare.compute_compare(cur_window=(3, 4), base_window=(1, 2), cur_load_rows=(), base_load_rows=(),
                                   cur_wait_rows=current, base_wait_rows=baseline, sql_compare_rows=(),
                                   config_diff_rows=())


def _points(name, *snap_values):
    return [dict(snapshot_id=snap, wait_type=name, total_wait_us=us) for snap, us in snap_values]


def test_new_and_disappearing_waits_use_complete_windows_and_omit_unknown_baselines():
    cur = _points("LOCK_EVENT", (3, 1000), (4, 45_001_000)) + _points("IO_EVENT", (3, 10), (4, 10))
    base = _points("IO_EVENT", (1, 10), (2, 20)) + _points("LWLOCK_EVENT", (1, 0), (2, 1000))
    result = _compare(cur, base)
    waits = {w.wait_class: w for w in result.wait_deltas}
    assert (waits["LOCK_EVENT"].cur_ms, waits["LOCK_EVENT"].base_ms, waits["LOCK_EVENT"].delta_ms) == (45000, None, None)
    assert (waits["LWLOCK_EVENT"].cur_ms, waits["LWLOCK_EVENT"].base_ms, waits["LWLOCK_EVENT"].delta_ms) == (None, 1, None)
    assert waits["IO_EVENT"].cur_ms == 0 and waits["IO_EVENT"].delta_ms == pytest.approx(-0.01)
    assert not any(e.metric == "LOCK_EVENT" for e in result.evidence)
    for missing in ([], _points("IO_EVENT", (2, 20)), _points("LOCK_EVENT", (1, 1000), (2, 10)) + base):
        lock = next(d for d in _compare(cur, missing).wait_deltas if d.wait_class == "LOCK_EVENT")
        assert (lock.cur_ms, lock.base_ms, lock.delta_ms) == (45000, None, None)
    uncaptured = _compare(cur, [])
    assert "缺少可比较的等待计时" in compare.render_compare_markdown(uncaptured)
    assert "45000.0ms" in compare.render_compare_markdown(uncaptured)
    measured_zero = _compare(cur, base + _points("LOCK_EVENT", (1, 1000), (2, 1000)))
    assert any(e.metric == "LOCK_EVENT" and e.value == 45000 and e.baseline == 0 for e in measured_zero.evidence)


def test_window_aggregates_keep_a_wait_class_that_appeared_only_in_the_incident():
    cur = [dict(wait_type="LOCK", total_wait_us=5_000_000), dict(wait_type="IO", total_wait_us=100000)]
    baseline = [dict(wait_type="IO", total_wait_us=100000)]
    lock = next(w for w in _compare(cur, baseline).wait_deltas if w.wait_class == "LOCK")
    assert (lock.cur_ms, lock.base_ms, lock.delta_ms) == (5000, None, None)


@pytest.mark.parametrize("slow,reuse", [
    ("env.fingerprint", False), ("env.wdr_load_series", False), ("env.fingerprint", True),
])
def test_env_profile_database_reads_share_one_process_deadline(tmp_path, monkeypatch, slow, reuse):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    script = """
import sys, time, json
from common.config import Connection
from common.env_profile import collector
class Runner:
    def run(self, name, params):
        if name == sys.argv[1]:
            time.sleep(3)
        if name == 'env.wdr_coverage':
            return [dict(min_snap_id=1, max_snap_id=4, total_snaps=4)]
        return []
t0 = time.monotonic()
conn = Connection(name='demo', type='gaussdb', host='localhost', port=5432, database='demo', user='demo')
if sys.argv[2] == 'True':
    p, _ = collector.build_or_reuse_profile(Runner(), conn, timeout_s=.15)
else:
    p = collector.collect_env_profile(Runner(), conn, timeout_s=.15)
print(json.dumps([time.monotonic() - t0, list(p.monitor_layer.skipped_items)]))
"""
    result = subprocess.run([sys.executable, "-c", script, slow, str(reuse)],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
                            timeout=1.25, check=True)
    elapsed, skipped = json.loads(result.stdout)
    assert elapsed < 0.5 and any(slow in s and "超时" in s for s in skipped)


class Runner:
    def __init__(self, rows):
        self.rows = rows

    def run(self, name, _values):
        return self.rows.get(name, [])


def _triage(tmp_path, query, rows=None, **kw):
    data = {
        "topsql.top_sql": [dict(unique_sql_id="42", calls=1, avg_ms=20, total_sec=.02, query="select * from app.invoice")],
        "change.recent_ddl": [dict(schema_name="app", object_name="unrelated", object_type="r")],
        **(rows or {}),
    }
    return pack.collect_triage(Runner(data), query_text=query, kb_dir=tmp_path / "missing",
                               detail_dir=tmp_path / "details", **kw)


def test_measured_query_window_without_its_baseline_is_available_but_cannot_explain_growth(tmp_path):
    row = dict(sql_id="73", query_sample="select total from app.invoice", cur_calls=3,
               cur_db_ms=15, cur_avg_ms=5, base_calls=None, base_db_ms=None,
               base_avg_ms=None, delta_db_ms=None, is_new_sql=None)
    result = _triage(tmp_path, "昨日夜间库变慢", {"diag.sql_baseline_compare": [row], "topsql.top_sql": []},
                     begin_snap=10, end_snap=12, base_begin_snap=1, base_end_snap=3)
    ev, = (e for e in result.evidence if e.source == "triage.sql_window_current")
    assert ev.value == 15 and ev.baseline is None and ev.contribution_pct is None
    assert "3 次" in ev.summary and "5.0 ms" in ev.summary and "app.invoice" in ev.objects
    assert not result.candidate_causes
    assert result.stop_decision.code == budget.STOP_EVIDENCE_INSUFFICIENT
    assert "基线" in result.stop_decision.reason and "未取得覆盖" not in result.stop_decision.reason
    assert summary.build_judgment_template(result)["inconclusive"]["confirmed_so_far"] == ev.summary
    assert ev.summary in summary.render_triage_stdout(result)


@pytest.mark.parametrize("query,expected,status", [
    ("接口要等几秒，帮我看看数据库", budget.STOP_DB_NORMAL, "db_normal"),
    ("昨日夜间付款变慢，能否定位", budget.STOP_EVIDENCE_INSUFFICIENT, "inconclusive"),
    ("请诊断 08:15 到 08:45 的延迟", budget.STOP_EVIDENCE_INSUFFICIENT, "inconclusive"),
])
def test_quiet_now_and_missing_incident_window_do_not_fan_out(tmp_path, query, expected, status):
    result = _triage(tmp_path, query)
    assert result.stop_decision.code == expected and not result.candidate_causes
    assert result.dispatch_plan.mode == "single" and not result.dispatch_plan.branches
    assert json.loads(summary.render_triage_stdout(result).splitlines()[-2]) == {"status": status}


@pytest.mark.parametrize("retained", ["未取到语句资料", "故障窗语句", "可用快照"])
def test_history_gap_requires_measured_source_coverage(tmp_path, retained):
    rows = {"env.obs_coverage": [{"src": "gs_asp", "row_cnt": 0}],
            "wdr.wdr_enabled": [{"enable_wdr_snapshot": "off"}]}
    if retained != "未取到语句资料":
        rows["env.obs_coverage"].append(
            {"src": "statement_history", "row_cnt": 2, "earliest": "2025-08-11 22:00", "latest": "2025-08-11 22:05"}
            if retained == "故障窗语句" else {"src": "statement_history", "row_cnt": 0})
    if retained == "可用快照":
        rows["wdr.snapshots"] = [{"snapshot_id": 5, "end_ts": "2025-08-11 22:30"}]
    result = _triage(tmp_path, "昨晚故障", rows, begin_time="2025-08-11 22:00", end_time="2025-08-11 22:30")
    assert not any(ev.source == "triage.history_coverage" for ev in result.evidence)
    assert "采证到此结束" not in summary.render_triage_stdout(result)


def test_user_incident_range_is_resolved_in_database_timezone_only_when_unambiguous():
    now = dt.datetime(2025, 8, 12, 20, tzinfo=dt.timezone.utc)
    query = "昨晚 22:00 到 22:30 为什么突然变慢？"
    assert assessment.relative_window(query, "Asia/Shanghai", now) == ("2025-08-12 22:00:00", "2025-08-12 22:30:00")
    assert assessment.relative_window(query, "UTC", now) == ("2025-08-11 22:00:00", "2025-08-11 22:30:00")
    for ambiguous in ("昨晚 22 点变慢", "昨晚 22:00 到 01:30", "昨晚 21:00 到 22:00 和 22:30 到 23:00"):
        assert assessment.relative_window(ambiguous, "UTC", now) == ("", "")


def test_recent_blocker_is_collected_once_and_rendered_from_the_historical_chain(tmp_path):
    from common.evidence import from_triage_pack
    from common.evidence.public_answer import render_public_answer
    from common.evidence.submission import prepare_submission

    query = "几分钟前卡住，现在已恢复，当时谁挡了谁？"
    now = dt.datetime(2025, 8, 12, 10, 10, tzinfo=dt.timezone.utc)
    begin, end = assessment.relative_window(query, "UTC", now)
    assert (begin, end) == ("2025-08-12 10:00:00", "2025-08-12 10:10:00")
    rows = {"lockwait.hist_status": [{"item": k, "value": v} for k, v in (
                ("samples_in_window", "32"), ("asp_sample_interval", "1"), ("asp_flush_rate", "2"))],
            "lockwait.hist_pairs": [{"waiter_sessionid": 71, "holder_sessionid": 42, "wait_event": "transactionid",
                "waiter_mode": "ShareLock", "waiter_query": "update app.demo set n = ?",
                "samples": 8, "first_seen": "2025-08-12 10:09:00", "last_seen": "2025-08-12 10:09:14"}],
            "lockwait.hist_sessions": [{"sessionid": 71, "application_name": "writer-demo"},
                {"sessionid": 42, "application_name": "holder-demo", "state": "idle in transaction"}]}
    result = _triage(tmp_path, query, rows, begin_time=begin, end_time=end)
    assert result.stop_decision.code == "STOP_EXPLAINED" and not result.dispatch_plan.branches
    compact = json.loads(summary.render_triage_stdout(result).splitlines()[-2])
    ledger = from_triage_pack(result, query_text=query)
    validated = prepare_submission(ledger, compact)
    assert validated.result.ok, validated.result.violations
    assert [a.role for a in validated.judgment.actions] == ["根治"]
    answer = render_public_answer(validated)
    assert all(v in answer for v in ("holder-demo", "writer-demo", "71", "42", "约 16 秒", "app.demo", "事务边界"))
    later = _triage(tmp_path, query, rows, begin_time="2025-08-12 10:11:00", end_time="2025-08-12 10:12:00")
    assert not later.candidate_causes


def test_direct_facts_and_sql_plans_group_by_object_and_keep_measured_comparisons(tmp_path):
    query = "下单更新卡住，报表查询变慢：select id from app.invoice where due = 3"
    data = {
        "lockwait.chain": [dict(sessionid="8", block_sessionid="7")],
        "lockwait.pairs": [dict(holder_pid="7", holder_sessionid="7", holder_state="idle in transaction",
                               holder_query="update app.invoice set due=3", waiter_pid="8", holder_app="accounting")],
        "emergency.snapshot_capture": [dict(sessionid="8", state="active", block_sessionid="7", client_connection=1)],
    }
    result = _triage(tmp_path, query, data)
    assert [b.id for b in result.dispatch_plan.branches] == ["B_SQL"]
    group, = result.candidate_causes
    assert group["title"] == "空闲事务持锁阻塞后续请求" and group["primary_object"] == "pid=7"
    assert {f["id"] for f in group["facts"]} == set(group["evidence_ids"])
    assert any("1/1" in f["summary"] and f["value"] == 100 for f in group["facts"])
    plan = EvidenceItem(id="E8", source="sqltune.plan", category="sql", metric="observed_plan",
                        objects=("app.invoice",), ts="09:00", summary="本次语句 select id from app.invoice。估算执行计划：Seq Scan on invoice。已核对索引目录。")
    groups = candidate_causes([*result.evidence, plan], query_text=query)
    assert [g["candidate_id"] for g in groups] == [group["candidate_id"], "E8"]
    assert groups[1]["evidence_ids"] == ["E8"] and "E8" not in group["evidence_ids"]
    assert not candidate_causes([plan], query_text="请诊断 select * from app.other")
    assert not candidate_causes(result.evidence, query_text="昨晚更新为何被阻塞")


def test_current_fact_questions_and_empty_wdr_have_no_parallel_branches(tmp_path):
    q = _triage(tmp_path, "当前数据库是什么版本，我连的是主还是备？", memory_pressure=True, wdr_requested=True)
    assert q.dispatch_plan.mode == "single" and not q.dispatch_plan.branches
    items = dispatch.infer_candidate_branches(wdr_requested=True)
    assert [br.id for br in items] == ["B_WDR_LOAD"]


def _selected_action(p, selection):
    row, = (r for r in action_candidates(p) if r["candidate_id"] == selection["candidate_id"])
    assert "approval" not in selection and "text" not in selection
    return row["action"]


def test_action_templates_select_measured_target_without_granting_authority(tmp_path):
    p = _triage(tmp_path, "更新卡住，请检查锁阻塞", _live_blocker())
    full_action, = summary.build_judgment_template(p)["actions"]
    compact_action, = json.loads(summary.render_triage_stdout(p).splitlines()[-2])["actions"]
    assert full_action["candidate_id"] == compact_action["candidate_id"]
    for selection in (full_action, compact_action):
        action = _selected_action(p, selection)
        assert action["target"] == p.candidate_causes[0]["primary_object"] == "pid=7"
        assert action["kind"] == "应用侧处理" and action["executor"] == "应用侧"
        assert action["approval"] == "需要且待审批" and action["manual"]


def test_closed_lock_triage_keeps_approval_pending_out_of_executable_actions(tmp_path):
    pack = _triage(tmp_path, "订单更新被锁住", _live_blocker())
    output = summary.render_triage_stdout(pack, "/tmp/current_ledger.json")
    assert "下一步直接 render" in output
    assert "应用负责人" in output and "确认业务结果后" in output
    assert "--judgment=-" in output
    selection, = json.loads(output.splitlines()[-2])["actions"]
    action = _selected_action(pack, selection)
    assert action["target"] == "pid=7" and action["approval"] == "需要且待审批"
    assert action["kind"] == "应用侧处理" and action["manual"]
    assert all(row["action"]["kind"] != "结束会话" for row in action_candidates(pack))


@pytest.mark.parametrize("chosen", [(), ("止血",), ("根治",), ("止血", "根治")])
def test_idle_blocker_keeps_both_application_actions_in_writing_material(tmp_path, chosen):
    from common.evidence import from_triage_pack
    from common.evidence.renderer import render_writing_views
    from common.evidence.submission import prepare_submission

    triage = _triage(tmp_path, "订单更新阻塞", _live_blocker())
    ledger = from_triage_pack(triage, query_text=triage.query_text)
    options = action_candidates(ledger)
    raw = summary.build_judgment_template(triage)
    raw["actions"] = [{"candidate_id": r["candidate_id"]} for r in options if r["action"]["role"] in chosen]
    submitted = prepare_submission(ledger, raw)
    assert submitted.result.ok, submitted.result.violations
    assert sorted(a.role for a in submitted.judgment.actions) == sorted(("止血", "根治"))
    _, (facts, instructions) = render_writing_views(ledger, submitted)
    first, separator, second = facts.partition("- P1 根治")
    assert separator and "- P0 止血" in first
    for section, option in zip((first, second), options):
        action = option["action"]
        assert "所据记录=" + "、".join(action["evidence_ids"]) in section
        assert "目标对象=" + action["target"] in section and "审批=" + APPROVAL_TEXT[action["approval"]] in section
        assert action["text"] not in section
        assert all(clause in section for clause in action["text"].rstrip("。").split("，"))
    assert "用自己的话讲" in instructions and "没采到等待方语句" in instructions
    assert "双方语句" not in instructions and "同一行更新冲突" not in instructions


def test_compact_template_keeps_applicable_rule_when_many_causes_use_space(tmp_path):
    blocked = [dict(sessionid=str(110 + i), block_sessionid=str(210 + i)) for i in range(8)]
    p = _triage(tmp_path, "多个更新请求发生阻塞", {"lockwait.chain": blocked})
    p = replace(p, kb_hits={"rules": [{"id": "GS-DEMO", "rule": "先由应用侧处理持锁事务"}]})
    out = summary.render_triage_stdout(p)
    tpl = json.loads(out.splitlines()[-2])
    assert len(out.encode()) <= 2048
    assert tpl["kb_adoption"]["adopted_rule_ids"] == ["GS-DEMO"]
    action = _selected_action(p, tpl["actions"][0])
    assert action["kb_ref_id"] == "GS-DEMO" and action["approval"] == "需要且待审批"


def test_parallel_lock_plan_gives_same_approval_scope_before_submission(tmp_path):
    pack = _triage(tmp_path, "上线后更新卡住，请查锁阻塞和近期变更", _live_blocker(), session_handle="demo")
    output = summary.render_triage_stdout(pack, "/tmp/ledger.json")
    assert "mode=fanout" in output
    selection, = json.loads(output.splitlines()[-2])["actions"]
    action = _selected_action(pack, selection)
    assert action["kind"] == "应用侧处理" and action["approval"] == "需要且待审批"
    assert selection["candidate_id"] in output.split("判断模板")[0] and "确认业务结果后" in output
    assert "B_LOCK" in output and "B_CHANGE" in output and "已核实证据组" in output
    assert len(output.encode()) <= 2048


@pytest.mark.parametrize("question,status,field", [
    ("接口要等几秒，帮我看看数据库", "db_normal", "handoff_direction"),
    ("昨日夜间付款变慢，能否定位", "inconclusive", "next_step"),
])
def test_unselected_next_action_stays_blank_in_full_template(tmp_path, question, status, field):
    p = _triage(tmp_path, question)
    tpl = summary.build_judgment_template(p)
    assert tpl["status"] == status and tpl[status][field] == ""


def test_sql_call_contribution_has_current_baseline_and_only_same_object(tmp_path):
    rows = {"diag.sql_baseline_compare": [
        dict(sql_id="11", cur_calls=120, base_calls=12, cur_db_ms=6000, base_db_ms=600, query_sample="select * from app.demo"),
        dict(sql_id="22", cur_calls=1, base_calls=0, cur_db_ms=5, base_db_ms=0, query_sample="select * from app.other"),
    ]}
    p = _triage(tmp_path, "哪些语句推高了数据库总耗时", rows, begin_snap=3, end_snap=4, base_begin_snap=1, base_end_snap=2)
    group, = p.candidate_causes
    fact, = group["facts"]
    assert group["primary_object"] == "SQL 11" and fact["value"] == 6000 and fact["baseline"] == 600
    assert "调用 120 / 12 次" in fact["summary"] and "累计增加 5400.0 ms" in fact["summary"]
    assert "候选" in summary.render_triage_stdout(p) and not any("SQL 22" in g["title"] for g in p.candidate_causes)


def _live_blocker():
    return {
        "lockwait.chain": [dict(sessionid="8", block_sessionid="7")],
        "lockwait.pairs": [dict(holder_pid="7", holder_sessionid="7", holder_state="idle in transaction",
                               holder_query="update app.invoice set due=3", waiter_pid="8", holder_app="accounting")],
        "emergency.snapshot_capture": [dict(sessionid="8", state="active", block_sessionid="7", client_connection=1)],
    }


def test_two_symptoms_on_different_tables_keep_each_objects_own_evidence(tmp_path):
    sql = "select amount from app.receipt order by amount"
    question = "更新 app.invoice 卡住，另一边查询也变慢：" + sql
    p = _triage(tmp_path, question, _live_blocker(), session_handle="demo-session")
    lock, = p.candidate_causes
    assert lock["primary_object"] == "pid=7"
    branch, = p.dispatch_plan.branches
    assert branch.id == "B_SQL" and branch.stdin == sql and "demo-session" in branch.args
    plan = EvidenceItem(id="E9", source="sqltune.plan", metric="observed_plan", objects=("app.receipt",),
                        summary="本次语句 " + sql + "。估算执行计划：Seq Scan on receipt。已核对索引目录。")
    groups = candidate_causes([*p.evidence, plan], query_text=question)
    assert [g["candidate_id"] for g in groups] == [lock["candidate_id"], "E9"]
    assert candidate_causes([*p.evidence, plan], query_text=question.replace("app.invoice", "app.other")) == [groups[1]]
    assert not candidate_causes(p.evidence, query_text="仅排查更新 app.other 卡住的原因")


def test_quiet_unscoped_history_and_factual_wording_cannot_start_parallel_work(tmp_path):
    stale = {"topsql.top_sql": [dict(unique_sql_id="61", calls=1, avg_ms=5000, total_sec=5,
                                    query="select amount from app.archive")]}
    p = _triage(tmp_path, "上线后业务偶发慢，请定位", stale)
    assert p.dispatch_plan.mode == "single" and "B_SQL" not in [b.id for b in p.dispatch_plan.branches]
    q = _triage(tmp_path, "帮我确认一下当前的数据库版本、主备角色和登录账号。", _live_blocker(), memory_pressure=True)
    assert not q.candidate_causes and q.dispatch_plan.mode == "single" and not q.dispatch_plan.branches


def test_compact_stdout_keeps_lock_measurements_and_both_runnable_branches(tmp_path):
    p = _triage(tmp_path, "上线后更新卡住，请查锁阻塞和近期变更", _live_blocker(), session_handle="demo-session")
    p = replace(p, kb_hits={"precedents": [{"id": "CASE-DEMO", "conclusion": "已确认",
                                            "action_conditions": ["需核对业务状态。" * 100]}]})
    out = summary.render_triage_stdout(p, "/tmp/current_ledger.json")
    assert len(out.encode()) <= 2048
    assert "mode=fanout" in out and [b.id for b in p.dispatch_plan.branches] == ["B_LOCK", "B_CHANGE"]
    assert "同一步" in out and "task 工具" in out and "subagent_type=gsdb-worker" in out
    for branch in p.dispatch_plan.branches:
        line = next(s for s in out.splitlines() if s.startswith(branch.id + " "))
        assert branch.command in line and "--session demo-session" in line and "--branch-deadline " in line
    assert "已核实证据组" in out and "1/1" in out and "100" in out and "CASE-DEMO" in out
    assert "/tmp/current_ledger.json" in out and json.loads(out.splitlines()[-2])["status"] == "confirmed"


def _case_and_rule(tmp_path):
    kb = tmp_path / "kb"
    (kb / "cases").mkdir(parents=True)
    (kb / "rules").mkdir()
    (kb / "kb.yaml").write_text("embeddings: {source: none}\n")
    (kb / "cases" / "S2-20251103-DEMO-账务阻塞.md").write_text("""---
id: S2-20251103-DEMO-账务阻塞
title: 账务更新受阻
system: DEMO
occurred_at: '2025-11-03'
conclusion: 已确认
source: 工单
versions: ['7.0.*']
dominant_wait_class: LOCK_EVENT
anti_patterns: [禁止首先断开数据库连接]
action_conditions: [只有应用不能响应时再评估人工处置]
---
## 现场
accounting 空闲事务持锁导致后续更新等待。原案曾获审批。
## 判断
前一事务未结束。
## 处置
由应用回收连接。旧案当时已审批断开，引用 GS-RESOLVED-IN-OLD-CASE。
""")
    (kb / "rules" / "holding.yaml").write_text("""- id: GS-HOLD-7
  status: active
  severity: 强制
  versions: ['7.0.*']
  rule: 空闲事务引发锁阻塞时先由应用释放连接，禁止首选断开数据库会话。
  keywords: [锁阻塞, 空闲事务, idle in transaction]
""")
    return kb


@pytest.mark.parametrize("state,version,rule,precedent", [
    ("idle in transaction", "7.0.0", True, True),
    ("active", "7.0.0", False, True),
    ("", "7.0.0", False, True),
    ("idle in transaction", "5.0.3", False, False),
])
def test_triage_matches_rule_to_measured_state_and_version(tmp_path, state, version, rule, precedent):
    from common.env_profile.schema import EnvProfile, VersionLayer

    kb = _case_and_rule(tmp_path)
    rows = _live_blocker() if state else {}
    if state:
        rows["lockwait.pairs"][0]["holder_state"] = state
    profile = EnvProfile(version_layer=VersionLayer(product="openGauss", patch=version))
    p = pack.collect_triage(Runner(rows), query_text="账务更新卡顿，请结合规范和先例排查",
                            env_profile=profile, kb_dir=kb, detail_dir=tmp_path / "details")
    features = pack._extract_triage_kb_features(p.time_model, p.lock_summary, p.sql_deltas, p.changes)
    assert "行锁" not in features["signals"]
    assert bool(p.kb_hits["precedents"]) == precedent
    assert [r["id"] for r in p.kb_hits["rules"]] == (["GS-HOLD-7"] if rule else [])
    stdout = summary.render_triage_stdout(p, "/data/gdaa/evidence/sample/ledger.json")
    assert len(stdout.encode()) <= 2048 and "subagent_type=" not in stdout
    template = json.loads(stdout.splitlines()[-2])
    if precedent:
        assert template["kb_adoption"]["precedent_matched"] is (False if state == "active" else None)
        if state == "active":
            assert template["kb_adoption"]["not_adopted_reason"] == "state=active"
            assert template["kb_adoption"]["rejected_precedent_evidence_ids"] == [template["root_causes"][0]["candidate_id"]]
        assert template["kb_adoption"]["adopted_rule_ids"] == (["GS-HOLD-7"] if rule else [])
        assert "原案现场" in stdout and "原案曾获审批" in stdout and "只有应用不能响应" in stdout
    if state:
        action = _selected_action(p, template["actions"][0])
        assert action["approval"] == "需要且待审批" and action["executor"] == "应用侧"
        assert action["kb_ref_id"] == ("GS-HOLD-7" if rule else "")
        assert "已审批" not in action["text"] and "断开" not in action["text"]
    else:
        assert not template.get("actions") and not p.candidate_causes
    assert "GS-RESOLVED-IN-OLD-CASE" not in stdout
    if rule:
        assert "禁止首先断开数据库连接" in stdout and "强制规范 GS-HOLD-7" in stdout
        assert p.kb_hits["rules"][0]["rule"] in stdout and "1/1" in stdout


def test_overlapping_sessions_without_profiles_keep_separate_reusable_ledgers(tmp_path):
    from common.evidence.ledger import from_triage_pack

    queries = [_triage(tmp_path, "上线后更新卡住", _live_blocker(), instance_key="demo__orders", session_handle=h)
               for h in ("session-a", "session-b")]
    first, second = (from_triage_pack(p) for p in queries)
    assert first.instance_key == second.instance_key == "demo__orders"
    assert first.ledger_id != second.ledger_id and first.pack_detail_file != second.pack_detail_file
    for handle, p in zip(("session-a", "session-b"), queries):
        assert all(b.args[b.args.index("--session") + 1] == handle for b in p.dispatch_plan.branches)


def test_many_lock_roots_keep_valid_template_and_leading_measurement_under_2kb(tmp_path):
    chain = [dict(sessionid=str(100 + i), block_sessionid=str(200 + i)) for i in range(25)]
    p = _triage(tmp_path, "多个更新卡住", {"lockwait.chain": chain})
    out = summary.render_triage_stdout(p, "/tmp/current_ledger.json")
    assert len(out.encode()) <= 2048 and len(p.candidate_causes) == 25
    assert "挡住 1 个等待会话" in out and "明细" in out
    assert json.loads(out.splitlines()[-2])["root_causes"][0]["candidate_id"] == p.candidate_causes[0]["candidate_id"]


def _risk_row():
    return dict(pid="7", sessionid="7", app_name="accounting", state="idle in transaction", xact_sec="36",
                held_locks="7", write_locks="5", direct_waiters="1", used_mem_mb="2")


def test_dispatched_current_lock_root_has_measured_risk_in_its_own_group(tmp_path):
    rows = {**_live_blocker(), "diag.xact_rollback_risk": [_risk_row()]}
    p = _triage(tmp_path, "上线后更新阻塞，请查锁链和近期变更", rows)
    assert p.dispatch_plan.mode == "fanout" and [b.id for b in p.dispatch_plan.branches] == ["B_LOCK", "B_CHANGE"]
    group, = p.candidate_causes
    risk, = [e for e in p.evidence if e.source == "confirm.xact_rollback_risk"]
    assert risk.id in group["evidence_ids"] and all(risk.id not in ids for ids in group["confirm_check"].values())
    assert risk.objects == ("pid=7",) and str(risk.value["write_locks"]) == "5" and risk.ts
    output = summary.render_triage_stdout(p, "/tmp/demo.json")
    assert "持有 5 个写锁" in output and "直接 render" in output and len(output.encode()) <= 2048


@pytest.mark.parametrize("overrides", [{"pid": "20"}, {"sessionid": "30"}, {"app_name": "other"},
                                        {"state": "active"}, {"direct_waiters": "0"}, {"write_locks": None}])
def test_incomplete_stale_or_other_session_risk_is_not_attached(tmp_path, overrides):
    rows = {**_live_blocker(), "diag.xact_rollback_risk": [{**_risk_row(), **overrides}]}
    p = _triage(tmp_path, "上线后更新阻塞，请查锁链和近期变更", rows)
    assert p.dispatch_plan.mode == "fanout" and not any(e.metric == "rollback_observation" for e in p.evidence)


@pytest.mark.parametrize("query,blocker", [("接口慢 5 秒", False), ("昨晚 22 点突然慢", True),
                                            ("当前数据库版本、主备角色和登录账号", True), ("现在下单卡住", True)])
def test_queries_with_no_dispatched_current_lock_branch_do_not_sample_rollback(tmp_path, query, blocker):
    calls = []
    class CountingRunner(Runner):
        def run(self, name, params):
            calls.append(name)
            return super().run(name, params)
    pack.collect_triage(CountingRunner(_live_blocker() if blocker else {}), query_text=query,
                        kb_dir=tmp_path / "none", detail_dir=tmp_path)
    assert "diag.xact_rollback_risk" not in calls


def test_slow_risk_read_stops_at_shared_triage_deadline_and_does_not_authorize_a_number(tmp_path):
    from threading import Event
    read_started, release = Event(), Event()
    class SlowRisk(Runner):
        def run(self, name, params):
            if name == "diag.xact_rollback_risk":
                read_started.set()
                release.wait(3)
                return [_risk_row()]
            return super().run(name, params)
    before = time.monotonic()
    try:
        p = pack.collect_triage(SlowRisk({**_live_blocker(), "change.recent_ddl": [{"object_name": "invoice"}]}),
                                query_text="上线后更新阻塞，请查锁链和近期变更",
                                timeout_s=.15, kb_dir=tmp_path / "none", detail_dir=tmp_path)
    finally:
        release.set()
    assert read_started.is_set() and time.monotonic() - before < .8
    assert p.dispatch_plan.mode == "fanout" and any("rollback_risk:超时" in text for text in p.skipped_items)
    assert not any(e.metric == "rollback_observation" for e in p.evidence)


def test_branch_restatement_cannot_supply_same_pid_risk_numbers(tmp_path):
    from common.evidence.ledger import from_triage_pack, merge_branch_results

    p = _triage(tmp_path, "上线后更新阻塞，请查锁链和近期变更", _live_blocker())
    raw = {"branch_id": "B_LOCK", "evidence": [{"source": "confirm.xact_rollback_risk", "metric": "rollback_observation",
           "objects": ["pid=7"], "value": _risk_row(), "summary": "持有 5 个写锁", "kind": "measured", "confirmed": True}]}
    ledger = merge_branch_results(from_triage_pack(p), [raw])
    claim = ledger.items[-1]
    assert not claim.confirmed and claim.kind == "inferred" and claim.source == "branch:B_LOCK"
    group, = candidate_causes(ledger.items, query_text=p.query_text)
    assert claim.id not in group["evidence_ids"]


def test_second_sql_root_keeps_observed_lock_mechanism_and_unobserved_lock_modes_still_fail(tmp_path):
    from common.evidence.ledger import append_items, from_triage_pack
    from common.evidence.submission import prepare_submission

    sql = "select amount from app.receipt order by amount"
    query = "更新 app.invoice 卡住，另一边查询变慢：" + sql
    p = _triage(tmp_path, query, _live_blocker())
    out = summary.render_triage_stdout(p, "/tmp/demo.json")
    short = json.loads(out.splitlines()[-2])
    lock_root, = short["root_causes"]
    assert lock_root["db_mechanism"] == "空闲事务持锁阻塞后续请求" and len(out.encode()) <= 2048
    plan = EvidenceItem(id="E9", source="sqltune.plan", metric="observed_plan", ts="09:00", objects=("app.receipt",),
                        summary="本次语句 " + sql + "。估算执行计划：Sort -> Seq Scan on receipt。"
                                "已核对索引目录。app.receipt 当前 17 页。")
    ledger = append_items(from_triage_pack(p, query_text=query), [plan])
    group = candidate_causes(ledger.items, query_text=query)[1]
    short["root_causes"].append({"candidate_id": group["candidate_id"], "db_mechanism": group["title"]})
    short["actions"][0]["text"] = "由应用负责人核对并结束持锁事务"
    short["actions"].append({"root_cause_id": "RC2", "priority": "P1", "text": "在测试库验证查询索引"})
    original = prepare_submission(ledger, short)
    assert original.result.ok
    assert not original.judgment.actions[1].evidence_ids
    short["actions"][0].update(why="释放事务持有的锁", verify="复查等待队列", risk_reason="可能回滚未提交的修改")
    short["actions"][1].update(target="app.receipt", evidence_ids=["E9"], why="核对扫描代价",
                               verify="复查查询计划", risk_reason="测试需要消耗数据库资源")
    assert prepare_submission(ledger, short).result.ok
    assert len(prepare_submission(ledger, short).judgment.confirmed_root_causes()) == 2
    lock_root["db_mechanism"] = "等待方申请 ShareLock，与持有者的 ExclusiveLock 冲突"
    assert not prepare_submission(ledger, short).result.ok


def test_empty_changes_keep_measured_zero_separate_from_unobserved_configuration(tmp_path):
    p = _triage(tmp_path, "上线后更新卡住", {"change.recent_ddl": []})
    obs, = [e for e in p.evidence if e.metric == "observed_changes"]
    assert "DDL 0 项" in obs.summary and "GUC 参数变化未取数" in obs.summary
    assert not p.candidate_causes and not p.dispatch_plan.branches


def test_degraded_lock_answer_identifies_the_measured_chain_only_for_its_window(tmp_path):
    from common.evidence.ledger import from_triage_pack
    from common.evidence.renderer import render_degraded_inconclusive

    query = "订单更新为什么被阻塞"
    live = _triage(tmp_path, query, _live_blocker())
    ledger = from_triage_pack(live, query_text=query)
    row, = [it for it in ledger.items if it.metric == "root_waiters"]
    observed = row.summary.split("，持锁方语句", 1)[0]
    text = render_degraded_inconclusive(ledger)
    assert observed in text and "还不能确定根因" in text
    assert "持锁方语句" not in text and "P0" not in text
    for other in (replace(ledger, query_text="昨天的订单为什么阻塞"),
                  replace(ledger, query_text="update audit.other_table 被阻塞"),
                  replace(ledger, query_text="数据库版本是多少"),
                  replace(ledger, eval_window={"begin": "08:10", "end": "08:20"}),
                  replace(ledger, items=tuple(replace(it, value=0) for it in ledger.items)),
                  replace(ledger, items=tuple(replace(it, confirmed=False) for it in ledger.items))):
        assert observed not in render_degraded_inconclusive(other)


def test_lock_submission_hint_leaves_extra_application_changes_unselected(tmp_path):
    live = _triage(tmp_path, "订单更新被阻塞", _live_blocker())
    output = summary.render_triage_stdout(live)
    assert "选择根因与处置编号" in output
    assert len(output.encode()) <= 2048
    selection, = json.loads(output.splitlines()[-2])["actions"]
    action = _selected_action(live, selection)
    assert action["approval"] == "需要且待审批" and action["evidence_ids"] == [live.candidate_causes[0]["candidate_id"]]
    assert all(s not in action["text"] for s in ("结束会话", "重启连接池", "外部接口"))


def test_action_candidates_survive_plan_branch_without_crossing_roots(tmp_path):
    from common.evidence import ActionItem, RootCause, from_triage_pack, merge_branch_results
    from common.evidence.grounding import action_scope_error
    from common.triage.candidates import action_candidates

    sql = "SELECT amount FROM app.invoice WHERE due = 3"
    p = _triage(tmp_path, "更新卡住，报表查询也慢：" + sql, _live_blocker())
    ledger = from_triage_pack(p, query_text=p.query_text)
    lock, prevention = action_candidates(p)
    assert [lock, prevention] == action_candidates(ledger)
    assert [row["action"]["role"] for row in (lock, prevention)] == ["止血", "根治"]
    assert prevention["action"]["target"] == lock["action"]["target"]
    observed = "本次语句 " + sql + "。估算执行计划：Seq Scan on invoice\n Filter: (due = 3)。已核对索引目录：未查到索引"
    branch = {"id": "plan", "evidence": [{"source": "sqltune.plan", "metric": "observed_plan",
                                           "summary": observed, "objects": ["app.invoice"]}]}
    updated = merge_branch_results(ledger, [branch])
    locked, still_prevention, index = action_candidates(updated)
    assert (locked, still_prevention) == (lock, prevention)
    assert len({row["candidate_id"] for row in (lock, prevention, index)}) == 3
    assert [row["action"]["target"] for row in (lock, index)] == ["pid=7", "app.invoice"]
    assert index["action"]["kind"] == "建索引" and " (due) " in index["action"]["text"] and "测试库" in index["action"]["text"]
    for candidate in (lock, prevention, index):
        direct = candidate["cause_candidate_id"]
        act = ActionItem.from_dict(candidate["action"])
        root = RootCause.from_dict({"primary_object": act.target, "evidence_ids": [direct]})
        assert act.evidence_ids == (direct,) and act.why and act.verify and act.risk_reason and act.manual
        assert act.approval != "需要且已取得" and not action_scope_error(act, root, updated)
    other = replace(updated.items[-1], summary=observed.replace("WHERE due = 3", "WHERE due = 9"))
    assert action_candidates(replace(updated, items=(*ledger.items, other))) == [lock, prevention]
    covered = replace(updated.items[-1], summary=observed.replace("未查到索引", "CREATE INDEX ix ON app.invoice USING btree (due)"))
    assert action_candidates(replace(updated, items=(*ledger.items, covered)))[-1]["action"]["kind"] == "复查观察"


def test_action_candidates_choose_only_current_applicable_lock_knowledge(tmp_path):
    from common.triage.candidates import action_candidates

    p = replace(_triage(tmp_path, "更新卡住", _live_blocker()), env_summary="demo｜openGauss 5.0.3，主库")
    body = "空闲事务持锁时优先由应用侧回收连接池并缩短事务边界。"
    required = {"id": "GS-XACT-002", "severity": "强制", "rule": body, "versions": ["5.0.*"]}
    book = {"id": "RB-XACT-001", "title": "空闲事务持锁", "steps": ["请应用负责人回收异常连接。"]}
    case = {"id": "S2-20250120", "title": "空闲事务持锁", "action": body, "conclusion": "已确认"}
    rules = [
        {**required, "id": "R-old", "expires_at": "2000-01-01"},
        {**required, "id": "R-other", "objects": ["app.other"]},
        {**required, "id": "R-version", "versions": ["7.0.*"]},
        {**required, "id": "R-deprecated", "superseded_by": "R-new"},
        {**required, "id": "R-stats", "rule": "查询遇到全表扫描时必须收集统计信息。"},
        required,
    ]
    p = replace(p, kb_hits={"rules": rules, "runbooks": [book], "precedents": [case, {**case, "id": "S-old", "superseded": [1]}]})
    acts = [row["action"] for row in action_candidates(p)]
    relief = [a for a in acts if a["role"] == "止血"]
    prevention = [a for a in acts if a["role"] == "根治"]
    assert [a["kb_ref_id"] for a in relief] == [required["id"], book["id"], case["id"]]
    assert [a["kb_ref_id"] for a in prevention] == [required["id"], case["id"]]
    assert all(a["kind"] == "应用侧处理" and a["approval"] != "需要且已取得" for a in acts)
    assert all("回收" in a["text"] for a in relief) and all("缩短" in a["text"] for a in prevention)
    active = replace(p, evidence=tuple(replace(e, summary=e.summary.replace("state=idle in transaction", "state=active"))
                                       for e in p.evidence))
    relief, prevention = [choice["action"] for choice in action_candidates(active)]
    assert [relief["role"], prevention["role"]] == ["止血", "根治"]
    for act in (relief, prevention):
        assert not act["kb_ref_id"] and "回收" not in act["text"]
        assert act["kind"] == "应用侧处理" and act["executor"] == "应用侧" and act["approval"] == "需要且待审批"
    assert prevention["target"] == relief["target"] and "持锁区间" in prevention["text"]


def test_action_candidates_ignore_unconfirmed_stale_and_unmeasured_load(tmp_path):
    from common.evidence import from_triage_pack
    from common.triage.candidates import action_candidates

    p = _triage(tmp_path, "更新卡住", _live_blocker())
    ledger = from_triage_pack(p, query_text=p.query_text)
    for subject in (replace(ledger, query_text="昨晚更新为何阻塞"),
                    replace(ledger, items=tuple(replace(e, ts="2000-01-01 10:00:00") for e in ledger.items)),
                    replace(ledger, items=tuple(replace(e, confirmed=False) for e in ledger.items)),
                    replace(ledger, items=tuple(replace(e, kind="inferred") for e in ledger.items)),
                    replace(ledger, items=tuple(replace(e, value=0) for e in ledger.items))):
        assert not action_candidates(subject)
    delta = EvidenceItem("E1", "triage.sql_delta", "语句 19 故障窗口调用及累计耗时均增加", metric="sql_calls_surge",
                         value=6000, baseline=350, objects=("19", "app.invoice"))
    rule = {"id": "GS-XACT-003", "rule": "高频小事务写入必须优先应用侧合并小事务。"}
    measured = replace(ledger, query_text="哪些调用推高了总耗时", items=(delta,), kb_hits={"rules": [rule]})
    read, = action_candidates(measured)
    assert read["action"]["kind"] == "复查观察" and read["action"]["target"] == "19" and not read["action"]["kb_ref_id"]
    batch, = action_candidates(replace(measured, items=(replace(delta, summary=delta.summary + "，实测为高频小事务逐条提交"),)))
    assert batch["action"]["kind"] == "合并小事务" and batch["action"]["kb_ref_id"] == rule["id"]


@pytest.mark.parametrize("started,sampled,allowed", [
    ("2026-10-20 09:00:05", "9:00", True),
    ("2026-10-20 09:00:05", "09:00:04", False),
    ("2026-10-20 09:00:05", "09:00:06", True),
    ("2026-10-20 23:59:59", "00:00:02", True),
    ("2026-10-20 09:00:05", "2026-10-20 09:00:06", True),
    ("2026-10-20 09:00:05", "2026-10-19 09:00:06", False),
])
def test_action_candidates_plan_clock_belongs_to_this_diagnosis(started, sampled, allowed):
    from common.evidence import EvidenceLedger
    from common.timeline import parse_ts

    plan = EvidenceItem("E1", "sqltune.plan", "本次语句 SELECT * FROM app.invoice。估算执行计划：Seq Scan on invoice。",
                        ts=sampled, metric="observed_plan", objects=("app.invoice",))
    ledger = EvidenceLedger("l", "demo", "openGauss 5.0.3", started_at=parse_ts(started).timestamp(), items=(plan,))
    assert bool(action_candidates(ledger)) == allowed


def test_action_candidates_use_only_steps_and_prerequisites_of_the_hit_runbook(tmp_path):
    from common.kb.feature_recall import Ref
    from common.triage.candidates import runbook_action_material

    ref = Ref("runbook:RB-LCK-001", "runbook", "空闲事务持锁", 1, meta={"file": "runbooks/demo/RB-LCK-001.md"})
    file = tmp_path / ref.meta["file"]
    file.parent.mkdir(parents=True)
    body = """---
id: RB-LCK-001
type: runbook
title: 空闲事务持锁
topics: [lock]
source: 内部手册
---
## 摘要
核对持锁连接并从应用侧处理。
## 步骤
先由应用侧回收空闲连接。
## 执行前提
业务负责人核实事务归属并确认可回收。
"""
    file.write_text(body, encoding="utf-8")
    extracted = runbook_action_material(ref, tmp_path)
    (tmp_path / "kb.yaml").write_text("embeddings: {source: none}\n")
    p = pack.collect_triage(Runner(_live_blocker()), query_text="空闲事务持锁且更新卡住，先由应用侧回收空闲连接吗",
                            kb_dir=tmp_path, detail_dir=tmp_path / "details")
    assert p.kb_hits["runbooks"][0]["action"] == extracted["action"]
    candidate, prevention = action_candidates(p)
    assert candidate["action"]["kb_ref_id"] == ref.short_id and "回收" in candidate["action"]["text"]
    assert prevention["action"]["role"] == "根治" and not prevention["action"]["kb_ref_id"]
    assert candidate["action"]["kb_conditions"] == ["业务负责人核实事务归属并确认可回收。"]
    file.write_text(body.replace("id: RB-LCK-001", "id: RB-LCK-002"), encoding="utf-8")
    assert "action" not in runbook_action_material(ref, tmp_path)
    assert "action" not in runbook_action_material(replace(ref, meta={"file": "../RB-LCK-001.md"}), tmp_path)
    cached = replace(ref, sections={"步骤": "归还对应的连接。", "执行前提": "经业务确认。"})
    assert runbook_action_material(cached, tmp_path) == {"action": "归还对应的连接。", "action_conditions": ["经业务确认。"]}
