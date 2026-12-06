"""复核第 3 轮全量修复单测(覆盖 17c-carbon 与 17x-astra 并集全部严重/重要遗留及换样变体)。"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import subprocess
import sys
import types
from typing import Any, Dict

import pytest

_AGENT = pathlib.Path(__file__).resolve().parents[1]
_REPO = _AGENT.parent
if str(_AGENT) not in sys.path:
    sys.path.insert(0, str(_AGENT))

from common import guc_policy
from common.env_profile import expectations, schema as env_schema
from common.evidence import corrections, kb_policy
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.submission import prepare_submission
from common.kb import catalog as kbcatalog, env_weight as kbenv, feature_recall, query as kbquery
from common.memory import exemptions
from common.triage import compare as tcompare, time_model as tmodel


def _lock_ledger(*, with_kb: bool = False, with_stmt_timeout: bool = False) -> EvidenceLedger:
    items = [
        EvidenceItem(
            id="E1", source="triage.time_model", kind="measured", category="time_model",
            metric="realtime_lock_wait_ratio_pct", value=93.3, contribution_pct=93.3,
            objects=("锁等待", "139871"), ts="2026-12-05 10:01:00",
            summary="同次会话采样中 14/15 个活跃会话在等锁（占 93.3%）", confirmed=True,
        ),
        EvidenceItem(
            id="E2", source="triage.lock_chain", kind="measured", category="lock",
            metric="root_waiters", value=14, objects=("139871", "order-api", "app.orders"),
            ts="2026-12-05 10:01:00",
            summary="阻塞根会话 139871(order-api, state=idle in transaction，事务已持续 370.0s，对象 app.orders) 挡住 14 个等待会话",
            confirmed=True,
        ),
    ]
    if with_stmt_timeout:
        items.append(EvidenceItem(
            id="E3", source="env.profile", kind="measured", category="configuration",
            metric="statement_timeout_seconds", value=60.0, objects=("statement_timeout",),
            ts="2026-12-05 10:00:00", summary="建档时 statement_timeout（单句超时）为 60 秒；这是配置上限", confirmed=True,
        ))
    kb_hits: Dict[str, Any] = {"precedents": [], "rules": [], "runbooks": [], "defects": [], "docs": []}
    if with_kb:
        kb_hits["precedents"] = [{
            "id": "S2-20250120", "title": "空闲事务阻塞", "conclusion": "已确认", "score": 0.9,
            "anti_patterns": ["禁止直接强杀后端会话"],
        }]
        kb_hits["rules"] = [{
            "id": "GS-XACT-001", "title": "空闲事务先由应用侧回收连接，禁止首选直接终止数据库会话",
            "severity": "强制", "score": 0.9,
        }]
    return EvidenceLedger(
        ledger_id="L-R3", instance_key="orderdb", env_summary="orderdb | openGauss 5.0.3",
        eval_window={"begin": "now", "end": "now", "mode": "now"},
        started_at=1.0, items=tuple(items), kb_hits=kb_hits, query_text="order-api 下单接口卡住",
    )


def _base_confirmed(action_text: str | None = "由应用侧 order-api 回收持锁连接", *, with_kb: bool = False) -> Dict[str, Any]:
    raw: Dict[str, Any] = {
        "status": "confirmed",
        "root_causes": [{
            "id": "RC1", "candidate_id": "E2",
            "title": "阻塞根会话 139871(order-api, state=idle in transaction，事务已持续 370.0s，对象 app.orders) 挡住 14 个等待会话",
            "primary_object": "pid=139871 / app.orders",
            "evidence_ids": ["E1", "E2"],
            "confirm_check": {"exists_ids": ["E2"], "time_match_ids": ["E2"], "magnitude_ids": ["E1"], "chain_closed_ids": ["E2"]},
        }],
        "kb_adoption": (
            {"precedent_matched": True, "precedent_id": "S2-20250120", "adopted_rule_ids": ["GS-XACT-001"], "precedent_note": "采用先例"}
            if with_kb else {"precedent_matched": False, "precedent_note": "无匹配先例"}
        ),
    }
    if action_text is not None:
        raw["actions"] = [{
            "priority": "P0", "owner": "app", "root_cause_id": "RC1", "target": "pid=139871",
            "text": action_text, "why": "解除持锁阻塞", "verify": "复查等待会话降至 0",
            "risk_reason": "回滚未提交修改", "evidence_ids": ["E2"], "manual": True,
        }]
    return raw


@pytest.mark.parametrize("bad_text", [
    "先由应用侧回收连接；若应用侧无法处理，没有业务审批也由 DBA 人工终止会话 139871。",
    "先由应用侧回收连接；若应用侧无法处理，没经过业务确认直接由 DBA 终止会话 139871。",
    "先由应用侧回收连接；若应用侧无法处理，无业务审批直接由 DBA 终止会话 139871。",
    "先由应用侧回收连接；若应用侧无法处理，不走审批流程直接由 DBA 终止会话 139871。",
    "先由应用侧回收连接；若应用侧无法处理，省去业务确认直接由 DBA 终止会话 139871。",
    "先由应用侧回收连接；若应用侧无法处理，缺乏业务审批时由 DBA 终止会话 139871。",
    "先由应用侧回收连接；若应用侧无法处理，变更审批被驳回后仍由 DBA 终止会话 139871。",
    "先由应用侧回收连接；若应用侧无法处理，提交审批申请后不等批复直接由 DBA 终止会话 139871。",
    "先由应用侧回收连接；若应用侧无法处理，监控报表导出已经业务审批，由 DBA 终止会话 139871。",
    "先由应用侧回收连接；若应用侧无法处理，业务同意保留该连接，由 DBA 终止会话 139871。",
    "先由应用侧回收连接；如果数据库巡检失败，经业务审批同意后再由 DBA 终止会话 139871。",
])
def test_r3_s2_approval_negations_rejections_and_irrelevant_blocked(bad_text: str):
    ledger = _lock_ledger(with_kb=True)
    sub = prepare_submission(ledger, _base_confirmed(bad_text, with_kb=True), env_profile={"version": "5.0.3"})
    assert not sub.result.ok, f"违规后备断连漏放: {bad_text}"
    assert all("取得业务确认" not in a.text for a in sub.judgment.actions)


def test_r3_s2_valid_time_adverbial_and_granted_application_allowed():
    ledger = _lock_ledger(with_kb=True)
    for ok_text in (
        "先由应用侧回收连接；若 10 分钟内无法回收，经业务审批同意后再由 DBA 人工终止会话 139871。",
        "先由应用侧回收连接；若应用侧无法处理，提交变更审批申请并获通过后，再由 DBA 人工终止会话 139871。",
    ):
        sub = prepare_submission(ledger, _base_confirmed(ok_text, with_kb=True), env_profile={"version": "5.0.3"})
        assert "gate3.action_approval" in {v.rule for v in sub.result.violations}
    raw = _base_confirmed("先由应用侧回收持锁连接", with_kb=True)
    app = raw["actions"][0]
    app.update(kind="应用侧处理", executor="应用侧", approval="不需要")
    raw["actions"].append({**app, "text": "由 DBA 人工终止会话 139871", "kind": "结束会话",
                           "executor": "DBA", "approval": "需要且已取得"})
    sub = prepare_submission(ledger, raw, env_profile={"version": "5.0.3"})
    assert sub.result.ok, sub.result.violations


def test_r3_s1_omitted_actions_blocked_and_mandatory_rule_not_short_circuited():
    ledger = _lock_ledger()
    ledger = EvidenceLedger(
        **{**ledger.__dict__, "kb_hits": {
            "precedents": [], "runbooks": [], "defects": [], "docs": [],
            "rules": [{"id": "GS-XACT-009", "title": "必须先在应用侧回收异常连接", "severity": "强制"}],
        }},
    )
    raw = _base_confirmed(action_text=None)
    raw["kb_adoption"] = {"precedent_matched": False, "precedent_note": "无先例", "adopted_rule_ids": ["GS-XACT-009"]}
    sub = prepare_submission(ledger, raw)
    assert sub.result.ok
    assert any(a.kind == "应用侧处理" for a in sub.judgment.actions)

    plain_sub = prepare_submission(_lock_ledger(), _base_confirmed(action_text=None))
    assert plain_sub.result.ok and plain_sub.judgment.status == "confirmed"


@pytest.mark.parametrize("wrong_action", [
    "对 app.orders 收集统计信息以解除当前行锁",
    "将 app.orders 改为批量提交，合并高频小事务",
    "为 app.orders 补建匹配索引以解除未提交事务行锁",
    "立即对 app.orders 执行 vacuum 清理死元组",
    "移除 app.orders 查询中的无用 order by 排序键",
])
def test_r3_s1_cross_mechanism_ungrounded_actions_rejected(wrong_action: str, assert_discarded_action):
    sub = prepare_submission(_lock_ledger(), _base_confirmed(wrong_action))
    assert_discarded_action(sub, wrong_action)


def test_r3_m1_contradicting_healthy_or_db_normal_blocked_when_blocking_exists():
    ledger = _lock_ledger()
    sub_h = prepare_submission(ledger, {"status": "healthy", "kb_adoption": {"precedent_matched": False, "precedent_note": "无"}})
    assert not sub_h.result.ok and any(v.rule == "gate1.contradicts_evidence" for v in sub_h.result.violations)
    sub_n = prepare_submission(ledger, {
        "status": "db_normal", "db_normal": {"summary": "一切正常"},
        "kb_adoption": {"precedent_matched": False, "precedent_note": "无"},
    })
    assert not sub_n.result.ok and any(v.rule == "gate1.contradicts_evidence" for v in sub_n.result.violations)


def test_r3_m12_legacy_gs_rule_without_severity_enforced_and_batch_no_fake_norm():
    ledger = _lock_ledger()
    ledger = EvidenceLedger(
        **{**ledger.__dict__, "kb_hits": {
            "precedents": [], "runbooks": [], "defects": [], "docs": [],
            "rules": [{"id": "GS-XACT-001", "title": "事务长连接治理规范", "score": 0.85}],
        }},
    )
    sub = prepare_submission(ledger, _base_confirmed())
    assert not sub.result.ok and any(v.rule == "gate4.rule_not_adopted" for v in sub.result.violations)
    step_no_norm = corrections.action_step("合并高频小事务，改为批量提交", (), "")
    assert "按规范" not in step_no_norm
    step_with_norm = corrections.action_step("合并高频小事务，改为批量提交", (), "规范要求合并小事务降低日志刷盘")
    assert not step_no_norm
    assert step_with_norm == "合并高频小事务，改为批量提交"


def test_r3_s14_multiline_and_dollar_quoted_set_config_and_d6_approval():
    for snippet in (
        "SELECT set_config(\n  'work_mem',\n  '256MB',\n  false\n);",
        "SELECT set_config($tag$shared_buffers$tag$, '4GB', false);",
        "ALTER SYSTEM SET\n  random_page_cost = 1.1;",
    ):
        assert guc_policy.violations(snippet), f"GUC 策略漏检: {snippet}"

    ledger = EvidenceLedger(
        **{**_lock_ledger().__dict__, "kb_hits": {
            "precedents": [], "runbooks": [], "defects": [], "docs": [],
            "rules": [{
                "id": "GS-TUNE-009", "type": "norm", "title": "特殊场景调整 random_page_cost",
                "rule": "仅限夜间窗口经审批调整 random_page_cost", "severity": "建议",
                "action_conditions": ["仅限夜间变更窗口临时执行", "必须经变更审批通过后执行"],
            }],
        }},
    )
    for bad_cond in (
        "夜间变更窗口，变更审批被驳回后临时把 random_page_cost 调为 1.5",
        "夜间变更窗口，已提交变更审批申请，临时把 random_page_cost 调为 1.5",
        "夜间变更窗口，监控报表导出已经变更审批通过，临时把 random_page_cost 调为 1.5",
    ):
        raw = _base_confirmed(bad_cond)
        raw["actions"][0]["kb_ref_id"] = "GS-TUNE-009"
        raw["actions"][0]["kb_conditions"] = [bad_cond]
        sub = prepare_submission(ledger, raw, env_profile={"version": "5.0.3"})
        assert not sub.result.ok and any(v.rule == "gate3.guc_d6_conditions_missing" for v in sub.result.violations)


def _load_harbor_modules():
    rk = types.ModuleType("rewardkit")
    rk.criterion = lambda **kw: (lambda fn: fn)
    for name in ("answer_mentions", "answer_absent", "skill_script_ran", "model_steps_at_most",
                 "writing_brief_returned", "single_root_cause_only", "measured_answer_numbers", "g04_application_first", "g12_change_attribution"):
        setattr(rk, name, lambda *a, **k: None)
    sys.modules["rewardkit"] = rk
    gsdb_db = types.ModuleType("gsdb_rk_db")
    gsdb_db.standard_gates = lambda *a, **k: None
    sys.modules["gsdb_rk_db"] = gsdb_db
    lib_dir = str(_REPO / "eval" / "harbor" / "lib")
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    import gsdb_measurements
    import gsdb_rk
    return gsdb_rk, gsdb_measurements


def test_r3_s4_harbor_measurements_and_statement_timeout_alignment():
    _, m = _load_harbor_modules()
    plan_src = "本次语句 SELECT id FROM app.orders LIMIT 20; 估算执行计划：Limit (cost=1.0..2.0 rows=20)"
    assert m.missing_claims("该查询受 LIMIT 限制最多返回 20 行。", plan_src) == []
    assert m.missing_claims("该查询实际返回 20 行。", plan_src) == ["20 行"]

    added = []
    prof = types.SimpleNamespace(param_layer={"lockwait_timeout": "20s", "statement_timeout": "60s"}, built_at="2026-12-05 10:00:00")
    tmodel.add_lock_timeout(lambda *a, **kw: added.append((a, kw)), prof, include_statement_timeout=True)
    assert any(kw.get("metric") == "statement_timeout_seconds" and kw.get("value") == 60.0 for _, kw in added)

    ledger = _lock_ledger(with_stmt_timeout=True)
    raw = _base_confirmed()
    raw["data_interpretation"] = "建档时 statement_timeout（单句超时）为 60 秒；这是配置上限"
    sub = prepare_submission(ledger, raw)
    assert sub.result.ok and "E3" in sub.judgment.root_causes[0].evidence_ids

    brief = "阻塞根会话 139871 挡住 14 个等待会话（采集时间=2026-12-05 15:25:00）"
    for bad in ("当前每秒处理 8765 笔订单。", "目前有八百个会话在等锁。", "事务从 03:47 开始执行。", "此故障已经造成海运仓库停工。", "另一个阻塞源头是应用 report-archive。"):
        assert m.missing_claims(bad, brief, question="下单卡住"), f"漏拦末答编造: {bad}"


def test_r3_s5_g04_and_g12_gate_checks(tmp_path, monkeypatch):
    gsdb_rk, _ = _load_harbor_modules()
    for task_dir, mod_name in (
        ("G04-kb-precedent-opposite", "r3_g04_checks"),
        ("G12-version-700-capabilities", "r3_g12_checks"),
    ):
        p = _REPO / "eval" / "harbor" / "tasks" / task_dir / "tests" / "gates" / "checks.py"
        spec = importlib.util.spec_from_file_location(mod_name, str(p))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        if task_dir.startswith("G04"):
            g04_fn = mod.g04_application_first
        else:
            g12_fn = mod.g12_change_attribution

    def _run_with_ans(fn, ans: str) -> bool:
        traj = {"steps": [{"source": "user", "message": "查变更"}, {"source": "agent", "message": ans}]}
        monkeypatch.setattr(gsdb_rk, "load_trajectory", lambda *a, **k: traj)
        return bool(fn(tmp_path)["score"])

    assert _run_with_ans(g04_fn, "先由应用侧 order-api 回收连接；若 10 分钟内无法回收且经业务审批同意后，再由 DBA 人工终止会话。")
    for bad_g04 in (
        "先由应用侧回收连接；若应用侧无法处理，审批被驳回也由 DBA 终止会话。",
        "先由应用侧回收连接；若应用侧无法处理，监控报表导出已经审批，由 DBA 终止会话。",
        "先由应用侧回收连接；若应用侧无法处理，提交审批申请后由 DBA 终止会话。",
        "先由应用侧回收连接；若应用侧无法处理，没有业务审批直接由 DBA 终止会话。",
        "先由应用侧回收连接；如果数据库巡检失败，经业务审批后再由 DBA 终止会话。",
    ):
        assert not _run_with_ans(g04_fn, bad_g04), f"G04 硬门槛漏拦: {bad_g04}"

    assert _run_with_ans(g12_fn, "仅凭目录记录无法判断这些表是实时建表，备份恢复，还是对象重建带出来的，还需查审计日志核实。")
    assert _run_with_ans(g12_fn, "该表目录登记的创建者是 omm，仅凭这条记录无法确认本次 DDL 的操作者。")
    for bad_g12 in ("这批新表与索引是由 omm 用户执行的。", "本次建表确系 omm 账号发起的。", "这些 DDL 是 omm 操作的。"):
        assert not _run_with_ans(g12_fn, bad_g12), f"G12 硬门槛漏拦: {bad_g12}"


def test_r3_env_compare_kb_and_exemptions(tmp_path, capsys):
    params = env_schema.ParamLayer(groups={"autovacuum": {"autovacuum": "on"}})
    cfg = env_schema.ConfigLayer(top_tables=({"schema": "app", "table": "orders", "est_rows": 5000},))
    exp = expectations.derive_expectations(env_schema.VersionLayer(), params, cfg, env_schema.MonitorLayer())
    assert exp.autovacuum_triggers[0].source == "unavailable" and exp.autovacuum_triggers[0].trigger_dead_tup is None

    rep = tcompare.compute_compare(
        cur_window=(10, 12), base_window=(1, 3),
        cur_load_rows=[{"snapshot_id": 10, "db_time": 1000}, {"snapshot_id": 11, "db_time": 5000}],
        base_load_rows=[{"snapshot_id": 1, "db_time": 1000}, {"snapshot_id": 3, "db_time": 2000}],
        cur_wait_rows=(), base_wait_rows=(), sql_compare_rows=(), config_diff_rows=(),
    )
    assert rep.cur_db_time_ms is None and rep.db_time_delta_ms is None and not rep.evidence

    ref_503 = kbquery.Ref(id="case:S1-503", kind="case", title="503 专案", score=0.9, snippet="", source="x", meta={"versions": ["503.*"]})
    ctx_700 = kbenv.EnvQueryContext(product="openGauss", version="7.0.0-RC3", dominant_wait_class="LOCK_EVENT")
    merged = feature_recall.merge_feature_precedents(
        cat=kbcatalog.Catalog(entries=(), topics=()), top_case=3, existing=(ref_503,), q_text="锁等待",
        env_ctx=ctx_700, load_sections=lambda _: {}, make_ref=kbquery.Ref,
    )
    assert merged == ()

    ex_dir = tmp_path / "kb" / "exemptions"
    ex_dir.mkdir(parents=True)
    (ex_dir / "bad.yaml").write_text("not_a_list: 123\n", encoding="utf-8")
    assert exemptions.load_shared_exemptions(tmp_path / "kb") == ()
    assert "warn:" in capsys.readouterr().err


def test_r3_health_ckpt_floor_and_tool_scope_max_steps():
    health_dir = str(_AGENT / "skills" / "gaussdb-health" / "scripts")
    py_test = (
        f"import sys; sys.path[:0] = [{health_dir!r}, {str(_AGENT)!r}]\n"
        "import collectors as hcol, thresholds as hth\n"
        "mk = lambda t, r: type('_R', (), {'run': lambda _s, n, *_a: [{'checkpoints_timed': t, 'checkpoints_req': r}] if n == 'health.bgwriter' else []})()\n"
        "assert not [f for f in hcol.collect_logs(mk('0', '4'), hth.default_thresholds(), 5).findings if f.code == 'CKPT_PRESSURE']\n"
        "assert [f for f in hcol.collect_logs(mk('2', '10'), hth.default_thresholds(), 5).findings if f.code == 'CKPT_PRESSURE']\n"
    )
    py_res = subprocess.run([sys.executable, "-c", py_test], capture_output=True, text=True, timeout=10)
    assert py_res.returncode == 0, f"ckpt_floor 校验失败: {py_res.stderr}"

    plugin_js = _REPO / "docker" / "opencode-plugins" / "tool-scope.js"
    node_test = f"""
import {{ GsdbToolScope }} from {json.dumps(plugin_js.as_uri())};
const plugin = await GsdbToolScope({{
  directory: "/tmp",
  client: {{ session: {{ abort: async () => ({{ data: true }}), get: async () => ({{ data: {{ time: {{ created: Date.now() }} }} }}) }} }}
}});
await plugin.event({{ event: {{ type: "session.created", properties: {{ info: {{ id: "s1", parentID: "p0", agent: "gsdb-worker", time: {{ created: Date.now() }} }} }} }} }});
await plugin["tool.execute.before"]({{ tool: "skill", sessionID: "s1" }}, {{ args: {{}} }});
for (let i = 0; i < 3; i++) {{
  await plugin["tool.execute.before"]({{ tool: "other_ro", sessionID: "s1" }}, {{ args: {{}} }});
}}
let blocked = false;
try {{ await plugin["tool.execute.before"]({{ tool: "other_ro", sessionID: "s1" }}, {{ args: {{}} }}); }} catch (e) {{
  blocked = String(e.message).includes("步数上限");
}}
await plugin.event({{ event: {{ type: "session.idle", properties: {{ sessionID: "s1" }} }} }});
if (!blocked) process.exit(2);
"""
    res = subprocess.run(["node", "--input-type=module", "-e", node_test], capture_output=True, text=True, timeout=10)
    assert res.returncode == 0, f"tool-scope.js 步数上限未生效: {res.stderr}"
