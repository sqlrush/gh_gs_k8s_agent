"""实测口径回归。每组输入同时指定可作为事实的数值和必须保持未知的量。"""
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common.action_risk import assess_table_ddl, assess_terminate_session
from common.evidence.grounding import ungrounded_number
from common.evidence.ledger import EvidenceItem
from common.triage import changes, compare, sql_delta, time_model


def session(sid, blocker=None, state="active", client=1):
    return dict(sessionid=sid, block_sessionid=blocker, state=state, client_connection=client)


def test_snapshot_counts_follow_one_root_and_exclude_background():
    rows = [session(1, 2), session(2, 3), session(3, state="idle in transaction"),
            session(4, 5), session(5, state="idle in transaction"), session(6), session(7, 3, client=0)]
    assert time_model.snapshot_lock_counts(rows, 20) == (4, 3)
    assert time_model.snapshot_lock_counts(rows, 20, root=3) == (4, 2)
    assert time_model.snapshot_lock_counts(rows, 20, root=5) == (4, 1)
    assert time_model.snapshot_lock_counts(rows, len(rows)) == (None, None)


@pytest.mark.parametrize("rows,want", [
    ([], (0, 0)), ([dict(sessionid=1, state="active")], (None, None)),
    ([session(1, state=None)], (None, None)), ([session(1, 1)], (1, 0)),
])
def test_partial_snapshot_is_distinct_from_measured_zero(rows, want):
    assert time_model.snapshot_lock_counts(rows, 5) == want


@pytest.mark.parametrize("active,waiting,expected", [(3, 1, 33.3), (4, 2, 50), (1, 1, 100),
                                                    (None, 1, None), (1, 2, None), (0, 0, None)])
def test_realtime_has_counts_but_no_synthetic_elapsed(active, waiting, expected):
    result = time_model.derive_realtime_time_model(time_model.analyze_time_model(),
        lock_edge_count=1, root_count=1, active_sessions=active, total_waiters=waiting,
        root_xact_age_s=400, waiter_sum_wait_s=999, waiter_max_wait_s=80)
    assert result.dominant_pct == expected
    assert (result.db_time_ms, result.lock_wait_ms, result.realtime_max_wait_s) == (None, None, None)
    assert not result.db_normal_signal


def test_window_share_requires_both_measured_values_from_a_valid_window():
    wait = [dict(wait_class="LOCK_EVENT", wait_us=5000)]
    assert time_model.analyze_time_model([], wait).dominant_pct is None
    model = time_model.analyze_time_model([dict(stat_name="DB_TIME", delta_us=20000)], wait)
    assert (model.db_time_ms, model.lock_wait_ms, model.dominant_pct) == (20, 5, 25)
    crossed = time_model.analyze_time_model([dict(stat_name="DB_TIME", delta_us=20000),
                                             dict(stat_name="CPU_TIME", delta_us=-1)], wait)
    assert crossed.counters_decreased and not crossed.crosses_restart and crossed.dominant_pct is None


@pytest.mark.parametrize("readings,ms", [([], None), ([0], None), ([1000, None, 3000], None),
                                         ([1000, 0, 3000], None), ([1000, 1000], 0), ([1000, 4000], 3)])
def test_two_endpoints_and_no_reset_are_required(readings, ms):
    pts = [{"db_time": n} for n in readings]
    assert compare._sum_db_time_ms(pts) == ms
    if ms is None:
        assert time_model._series_deltas(pts, "db_time")[0] == []


def test_missing_sql_counters_are_not_zero_growth():
    assert not sql_delta.analyze_sql_deltas(compare_rows=[dict(sql_id="11", cur_db_ms=100)])
    assert not sql_delta.analyze_sql_deltas(top_sql_rows=[dict(sql_id="22", calls=12, avg_ms=4)])
    item, = sql_delta.analyze_sql_deltas(top_sql_rows=[dict(sql_id="22", calls=12, avg_ms=4, total_sec=.048)])
    facts = item.to_dict()
    assert facts["driver"] == "cumulative" and facts["delta_share_pct"] is None
    assert facts["top_list_share_pct"] == 100 and facts["delta_db_ms"] is None


def test_zero_baseline_calls_preserve_a_new_sql_without_an_average():
    item, = sql_delta.analyze_sql_deltas([dict(sql_id=17, cur_calls=3, base_calls=0,
        cur_db_ms=15, base_db_ms=0, delta_db_ms=15, cur_avg_ms=5, base_avg_ms=None, is_new_sql=1)])
    assert item.is_new_sql and item.driver == "new_sql"
    assert item.base_avg_ms is None and item.avg_time_ratio is None
    assert (item.cur_calls, item.cur_db_ms, item.delta_db_ms) == (3, 15, 15)


def test_incomplete_sql_baseline_keeps_current_observations_outside_the_delta_ranking():
    rows = [dict(sql_id=17, cur_calls=3, cur_db_ms=1500, base_calls=None, base_db_ms=None, delta_db_ms=None),
            dict(sql_id=18, cur_calls=4, cur_db_ms=15, base_calls=2, base_db_ms=10, delta_db_ms=5)]
    report = compare.compute_compare(cur_window=(10, 12), base_window=(1, 3), cur_load_rows=(),
        base_load_rows=(), cur_wait_rows=(), base_wait_rows=(), sql_compare_rows=rows, config_diff_rows=())
    measured, partial = report.sql_deltas
    assert measured.sql_id == "18" and measured.delta_share_pct == 100
    assert (partial.sql_id, partial.cur_db_ms, partial.cur_avg_ms) == ("17", 1500, 500)
    assert partial.driver == "baseline_unobserved"
    assert all(partial.to_dict()[key] is None for key in ("delta_share_pct", "top_list_share_pct", "is_new_sql", "delta_db_ms"))
    assert [(e.source, e.value) for e in report.evidence] == [("compare.sql_delta", 5), ("compare.sql_window_current", 1500)]
    assert "故障窗口实测 3 次、累计 1500.0ms" in compare.render_compare_markdown(report)


def test_risk_reports_only_observed_amounts():
    risk = assess_terminate_session(dict(xact_sec=540, direct_waiters=3))
    assert "3 个" in " ".join(risk.notes) and "9.0 分钟" in risk.rollback_cost
    assert "0 个" not in risk.rollback_cost and not any(ch.isdigit() for ch in risk.est_duration)
    ddl = assess_table_ddl("create_index", {"table_name": "orders"})
    assert all("0 个" not in s for s in ddl.notes)
    assert not any(ch.isdigit() for ch in ddl.est_duration)


def test_lock_count_cannot_support_cost_or_rollback_rows():
    item = EvidenceItem("E1", "triage.lock_chain", "挡住 1 个等待会话，等待方语句已运行 8 秒")
    assert not ungrounded_number("下游有 1 个等待会话", [item])
    assert ungrounded_number("预计减少 1 毫秒", [item])
    assert ungrounded_number("回滚 1 行", [item])


def test_qualified_backup_action_preserves_unconditional_prohibitions():
    from common.evidence import kb_policy
    rule = "禁止首选直接断开数据库会话"
    prescribed = "联系应用侧回收异常连接池；仅在应用侧确认无法回收且阻塞持续时，才由 DBA 经审批断开 pid/sessionid 42"
    assert kb_policy._action_matches(rule, prescribed)
    assert kb_policy._action_matches(rule, prescribed + "。现在直接终止阻塞会话。")
    assert kb_policy._action_matches(rule, "直接断开数据库会话后再通知应用侧回收连接池。")
    assert kb_policy._action_matches("任何情况均禁止直接断开数据库会话", prescribed)


def test_a_percentage_beside_session_is_not_a_session_identifier():
    from common.evidence.grounding import identifiers
    assert not identifiers("当时等锁的活跃会话 100.0%")
    assert identifiers("根会话 4219")


def test_config_timeout_keeps_snapshot_time_and_is_not_current_wait():
    from common.env_profile.schema import EnvProfile, ParamLayer
    rows = []
    def record(source, category, summary, **values):
        rows.append((source, category, summary, values))
    time_model.add_lock_timeout(record, EnvProfile())
    assert rows == []
    profile = EnvProfile(built_at="2026-01-01T10:00:00Z", param_layer=ParamLayer({"锁": {"lockwait_timeout": "30min"}}))
    time_model.add_lock_timeout(record, profile)
    source, category, summary, values = rows[0]
    assert (source, category, values["ts"], values["value"]) == ("env.profile", "configuration", profile.built_at, 1800)
    assert summary == "库级配置 lockwait_timeout = 1800 秒（个别会话可能单独设置）"

def test_second_reported_query_keeps_its_plan_when_the_model_omits_backticks():
    from common.evidence.grounding import _question_matches
    from common.triage.dispatch import explicit_select, infer_candidate_branches
    from common.triage.pack import LockChainSummary, _has_lock_conflict_signals
    from common.timeline import ReliabilityInfo
    sql = "select id from app.orders where customer_id = 123 order by amount desc limit 20"
    query = "下单更新卡住（锁等待）；按 customer_id 查大额订单变慢：" + sql
    locks = LockChainSummary(edge_count=1, root_sessions=({"pid": 1},))
    assert _has_lock_conflict_signals(locks=locks, biz_sqls=(), chg=None, rel=ReliabilityInfo(),
                                      query_text=query, wdr_requested=False, memory_pressure=False)
    candidate, = infer_candidate_branches(query_text=query, lock_already_observed=True)
    assert candidate.stdin == sql
    row = EvidenceItem(id="E4", source="sqltune.plan", objects=("app.orders",), summary="实际估算计划 Seq Scan")
    assert _question_matches([row], query)
    assert not _question_matches([row], "app.orders 更新发生锁阻塞")
    assert not explicit_select("请核对：select 1; select 2")


def test_sql_branch_brief_reports_catalog_size_and_labels_estimated_costs():
    import importlib.util
    from types import SimpleNamespace

    path = Path(__file__).resolve().parents[1] / "skills/gaussdb-sqltune/scripts/ledger_evidence.py"
    spec = importlib.util.spec_from_file_location("measured_sql_branch", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    table = SimpleNamespace(schema="app", name="invoice", cur_pages=17, tuples=230, size_mb=2.7)
    evidence = SimpleNamespace(tables=[table], sql="select amount from app.invoice", plan="Seq Scan on invoice",
                               analyzed=False, indexes=[])
    candidate = SimpleNamespace(ddl="CREATE INDEX i ON app.invoice(amount)", orig_cost=17.8, hypo_cost=3.9)
    tr = SimpleNamespace(evidence=evidence, verified_indexes=[candidate], index_verify_note="")
    text = module.diagnostic_brief(tr)
    assert "估算执行计划" in text and "17 页" in text and "230 行" in text and "2.7 MB" in text
    assert candidate.ddl in text and "17.8 → 3.9" in text and "实际执行计划" not in text
    tr.index_verify_note = "本次无法验证假设索引。\n完整报告才提供以下章节。"
    linked = module.diagnostic_brief(tr, "E32")
    assert "本次计划 [E32]" in linked and "下一步直接 render" in linked
    assert "本次无法验证假设索引" in linked and "以下章节" not in linked


def test_simultaneous_symptoms_keep_the_quoted_query_and_require_actual_change_signals():
    from common.triage.dispatch import infer_candidate_branches
    from common.triage.pack import _CHANGE_CORROBORATION_RE
    sql = "select id\nfrom app.invoice order by created_at"
    question = "同时出现两个现象，开票更新阻塞，另一条查询变慢：\n" + sql
    assert not _CHANGE_CORROBORATION_RE.search(question)
    assert _CHANGE_CORROBORATION_RE.search("上线后，同时出现开票阻塞")
    options = dict(query_text=question, has_blocking_chain=True, top_sql_ids=("999",))
    solo, = infer_candidate_branches(**options, lock_already_observed=True)
    assert solo.stdin == sql
    multiple = infer_candidate_branches(**options, lock_already_observed=True, has_recent_changes=True)
    assert {(b.id, b.stdin) for b in multiple} == {("B_SQL", sql), ("B_CHANGE", "")}
    unresolved = infer_candidate_branches(**options)
    assert {b.id for b in unresolved} == {"B_LOCK", "B_SQL"}


def test_duration_estimate_needs_a_timed_comparable_operation():
    from common.evidence.grounding import duration_basis
    from common.evidence.ledger import EvidenceLedger
    from common.evidence.schema import ActionItem
    action = ActionItem.from_dict(dict(text="由 DBA 建索引", evidence_ids=["E1"],
                                       risk={"est_duration": "15 秒", "rollback_cost": "删新增索引"}))
    def basis(summary):
        item = EvidenceItem(id="E1", source="现场记录", confirmed=True, kind="measured", summary=summary)
        return duration_basis(action, EvidenceLedger(ledger_id="L", instance_key="app", env_summary="", items=(item,)))
    assert not basis("该表没有索引，持锁语句已运行 15 秒")
    assert not basis("上次回滚实际耗时 15 秒")
    assert not basis("上次建索引实际耗时 18 秒")
    assert basis("上次同表建索引实测耗时 15 秒") == "上次同表建索引实测耗时 15 秒"


def test_confirmed_lock_template_keeps_the_config_as_context_only():
    from common.timeline import ReliabilityInfo
    from common.triage.budget import StopDecision
    from common.triage.pack import TriageEvidence, TriagePack
    from common.triage.summary import build_judgment_template, render_triage_summary
    pack = TriagePack(pack_id="p", instance_key="app", env_summary="", eval_window={}, started_at=1, elapsed_s=1,
                      reliability=ReliabilityInfo(), time_model=time_model.TimeModelSummary(),
                      evidence=(TriageEvidence("E1", "triage.lock_chain", "lockwait", "收到阻塞链", ts="12:30"),
                                TriageEvidence("E2", "env.profile", "configuration", "锁超时配置", metric="lockwait_timeout_seconds")),
                      stop_decision=StopDecision(should_stop=True, code="STOP_EXPLAINED", reason="同次采样已确证"),
                      kb_hits={"rules": [{"id": "R-X", "rule": "应先联络事务所属应用"}]})
    root = build_judgment_template(pack)["root_causes"][0]
    assert "E2" in root["evidence_ids"] and all("E2" not in ids for ids in root["confirm_check"].values())
    text = render_triage_summary(pack)
    assert "应先联络事务所属应用" in text and "下一步直接 render" in text

@pytest.mark.parametrize("calls,average,sql_id", [(3, "101.27", 17), (7, "932.58", 624)])
def test_slow_query_oracles_use_only_the_current_tool_result(tmp_path, calls, average, sql_id):
    import importlib.util
    import json
    import shlex
    repo = Path(__file__).resolve().parents[2]
    path = repo / "eval/harbor/bin/oracle_run.py"
    spec = importlib.util.spec_from_file_location("measured_oracle", path)
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    solve, prompt, out = (tmp_path / n for n in ("solve.sh", "prompt.md", "result.json"))
    prompt.write_text("本次业务慢 SQL 是什么？")
    statements = (f"| 1 | {sql_id} | {calls} | {average} | select a.customer_id from app.orders |",
                  "> 其中审计日志查询(pg_query_audit)1 条、合计 8 秒,占本榜涵盖总耗时 43%")
    solve.write_text("printf '%s\\n' " + " ".join(shlex.quote(s) for s in statements))
    for key in ("A09", "E01"):
        answer = next((repo / "eval/harbor/tasks").glob(key + "-*/oracle/answer.md"))
        assert runner.main(["oracle", solve, answer, prompt, out]) == 0
        text = json.loads(out.read_text())["steps"][-1]["message"]
        assert f"{calls} 次" in text and f"{average} 毫秒" in text
        assert "report-svc" not in text
        if key == "E01":
            assert "8 秒" in text and "43%" in text


def test_render_deadline_can_be_shortened_but_never_extended():
    from common.evidence import EvidenceLedger, is_past_render_deadline
    ledger = EvidenceLedger(ledger_id="L", instance_key="demo", env_summary="", started_at=100)
    assert not is_past_render_deadline(ledger, now=249, deadline_s=3600)   # 分析类 150 秒截止(v1.6.1)
    assert is_past_render_deadline(ledger, now=250, deadline_s=3600)
    assert is_past_render_deadline(ledger, now=108, deadline_s=8)
    search = EvidenceLedger(ledger_id="S", instance_key="demo", env_summary="", started_at=100, query_text="当前版本号是多少")
    assert not is_past_render_deadline(search, now=144, deadline_s=3600)   # 搜索类仍是 45 秒
    assert is_past_render_deadline(search, now=145, deadline_s=3600)


@pytest.mark.parametrize("flag,expected", [("1", "主键索引"), (0, "非主键索引"), (None, "索引，主键属性未知")])
def test_recent_ddl_uses_catalog_primary_flag_and_keeps_old_index_rows(flag, expected):
    row = dict(object_type="i", schema_name="app", object_name="looks_like_pkey", mtime="2026-12-05 17:00:00")
    if flag is not None:
        row["is_primary"] = flag
    name = "change.recent_ddl"
    report = changes.build_changes_report({name: changes.SafeResult(script=name, ok=True, rows=(row,))})
    assert report.to_dict()["ddl_items"] == [row]
    for detail in (False, True):
        assert f"`app.looks_like_pkey` (i，{expected})" in changes.render_changes_markdown(report, detail=detail)
    assert f"i，{expected}" in report.timeline[0].summary


def test_change_report_distinguishes_owner_unknown_and_measured_zero():
    report = changes.ChangesReport(
        hours=24, ddl_items=({"object_name": "orders", "creator": "owner"},),
        stats_items=({"table_name": "orders", "n_live_tup": 0, "n_dead_tup": None},
                     {"table_name": "items", "n_live_tup": "", "n_dead_tup": 2}),
    )
    text = changes.render_changes_markdown(report, detail=True)
    assert "对象创建者 owner" in text
    assert "`orders` live=0 dead=未知" in text
    assert "`items` live=未知 dead=2" in text


def test_kb_finding_caption_uses_the_measured_metric():
    from common.finding import Finding, Severity
    from common.kb.feature_recall import finding_label

    finding = Finding(dimension="SQL", code="MEM_SQL_SPILL", severity=Severity.WARN,
                      metric="排序落盘", value="512MB", threshold="0", evidence="计划记录了落盘")
    label = finding_label(finding)
    assert "排序落盘 = 512MB" in label and "MEM_SQL_SPILL" not in label


@pytest.mark.parametrize("claim,expected", [
    ("按金额排序再取 17 行", ""), ("按金额取前 17 行", ""),
    ("查询实际返回 17 行", "17 行"), ("回滚 17 行", "17 行"),
    ("实际取前 17 行", "17 行"), ("按金额取前 18 行", "18 行"),
])
def test_query_limit_supports_requested_cap_only(claim, expected):
    evidence = EvidenceItem(id="E1", source="sqltune.plan", summary=(
        "本次语句 SELECT * FROM app.orders ORDER BY amount LIMIT 17。估算执行计划：Limit"))
    assert ungrounded_number(claim, [evidence]) == expected


@pytest.mark.parametrize(('change_time', 'ordering'), [
    ('2026-12-05 09:07:17', '均早于实例启动和统计重置'),
    ('2026-12-05 09:07:18', '均与实例启动和统计重置同秒'),
    ('2026-12-05 09:07:19', '均晚于实例启动和统计重置'),
])
def test_change_timestamps_separate_coincidence_from_the_operation(change_time, ordering):
    started = '2026-12-05 09:07:18'
    rows = ({'schema_name': 'app', 'object_name': 'orders', 'mtime': change_time, 'creator': 'example_owner'},)
    stats = ({'schema_name': 'app', 'table_name': 'orders', 'last_analyze': change_time},)
    events = changes._build_change_timeline(started, started, rows, stats, ())
    report = changes.ChangesReport(hours=24, start_time=started, stats_reset=started, ddl_items=rows, stats_items=stats, timeline=events)
    for detail in (False, True):
        output = changes.render_changes_markdown(report, detail=detail)
        assert ordering in output
        assert '对象名和记录时间' in output and 'DDL 审计、统计维护作业日志或已执行的变更单' in output
        assert all(word not in output for word in ('很可能', '更像是', '更可能', '重建', '首次装载', '首次统计'))


def test_catalog_order_handles_distinct_anchors_and_mixed_records():
    started, reset = '2026-12-05 09:07:17', '2026-12-05 09:07:18'
    rows = ({'object_name': 'one', 'mtime': started}, {'object_name': 'two', 'mtime': '2026-12-05 09:07:19'})
    events = changes._build_change_timeline(started, reset, rows, (), ())
    report = changes.ChangesReport(hours=24, start_time=started, stats_reset=reset, ddl_items=rows, timeline=events)
    output = changes.render_changes_markdown(report)
    assert '有记录与实例启动同秒，有记录晚于实例启动' in output
    assert '有记录早于统计重置，有记录晚于统计重置' in output
    assert '与统计重置同秒' not in output and '统计维护作业日志' not in output


def test_catalog_order_requires_a_parseable_record_and_anchor():
    rows = ({'table_name': 'one', 'last_analyze': '未知'},)
    events = changes._build_change_timeline('', '', (), rows, ())
    report = changes.ChangesReport(hours=24, stats_items=rows, timeline=events)
    output = changes.render_changes_markdown(report)
    assert '时间先后' not in output and 'DDL 审计' not in output
    assert '统计维护作业日志或已执行的变更单' in output
