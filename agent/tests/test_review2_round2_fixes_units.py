"""复核第 2 轮（17 / 17c 并集）全部 6 项问题的深度对抗与正例回归单测。"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
AGENT = ROOT / "agent"
HARBOR = ROOT / "eval/harbor"
if str(AGENT) not in sys.path:
    sys.path.insert(0, str(AGENT))

from common import guc_policy
from common.evidence import (
    EvidenceItem,
    EvidenceLedger,
    StructuredJudgment,
    corrections,
    gate,
    kb_policy,
    prepare_submission,
    renderer,
    validate,
)
from common.triage import dispatch


def _load_file(name, path, patch):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    patch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


class _Registry(types.ModuleType):
    def __init__(self):
        super().__init__("rewardkit")
        self.calls = {}

    def criterion(self, **description):
        return lambda fn: fn

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)

        def register(*args, **kwargs):
            self.calls.setdefault(name, []).append((args, kwargs))

        return register


@pytest.fixture
def harbor_gate(monkeypatch, tmp_path):
    reg = _Registry()
    monkeypatch.setitem(sys.modules, "rewardkit", reg)
    monkeypatch.setattr(sys, "path", list(sys.path))
    _load_file("gsdb_measurements", HARBOR / "lib/gsdb_measurements.py", monkeypatch)
    shared = _load_file("gsdb_rk", HARBOR / "lib/gsdb_rk.py", monkeypatch)
    _load_file("gsdb_rk_db", HARBOR / "lib/gsdb_rk_db.py", monkeypatch)

    def run(task_id, criterion, answer, *, steps=()):
        reg.calls.clear()
        target = next((HARBOR / "tasks").glob(task_id + "-*/tests/gates/checks.py"))
        mod = _load_file("r2_gate_task", target, monkeypatch)
        traj = {"steps": [*steps, {"source": "agent", "message": answer}]}
        monkeypatch.setattr(shared, "load_trajectory", lambda: traj)
        func = getattr(mod, criterion, None) or getattr(shared, criterion)
        # 这三项保留历史辅助函数的原始正反例。实际生效的门槛由全题注册用例独立验证。
        if criterion == "measured_answer_numbers":
            return func(tmp_path, "brief")["score"]
        if criterion in {"g04_application_first", "g12_change_attribution"}:
            return func(tmp_path)["score"]
        return all(func(tmp_path, *args)["score"] for args, _ in reg.calls[criterion])

    return run, shared, tmp_path


def _tool_step(cmd, output):
    return {
        "source": "agent",
        "tool_calls": [{"tool_call_id": "1", "function_name": "bash", "arguments": {"command": cmd}}],
        "observation": {"results": [{"source_call_id": "1", "content": output}]},
    }


def _approved_brief(body):
    return _tool_step(
        "python3 skills/gaussdb-diagnose/scripts/diagnose.py render --ledger ledger.json",
        "【证据门校验通过｜写作素材】结论状态：已确证\n" + body,
    )


def _lock_ledger_and_judgment(action_text, *, with_kb=True, extra_actions=(), pid="139871"):
    e1 = EvidenceItem(
        "E1", "triage.lock_chain",
        f"根会话 pid={pid}（order-api，state=idle in transaction）持有 app.orders 行锁阻塞 1 个等待会话",
        objects=(f"pid={pid}", "order-api", "app.orders"),
        category="lockwait", metric="waiters", value=1, ts="10:02:00",
    )
    kb_hits = {
        "precedents": [{
            "id": "S2-20250120", "type": "case", "score": 0.9, "conclusion": "已确认",
            "title": "空闲事务持锁阻塞订单更新",
            "distinguishing_evidence": "根会话 state=idle in transaction",
            "anti_patterns": ["严禁直接在数据库里结束会话"],
        }],
        "rules": [{
            "id": "GS-XACT-001", "type": "norm", "severity": "error", "score": 0.9,
            "title": "空闲事务先由应用侧回收连接，不直接在数据库里结束会话",
        }],
    } if with_kb else {}
    ledger = EvidenceLedger("L-R2", "orderdb", "orderdb｜openGauss 5.0.3，主库", items=(e1,), kb_hits=kb_hits)
    checks = {k: ["E1"] for k in ("exists_ids", "time_match_ids", "magnitude_ids", "chain_closed_ids")}
    adoption = (
        {"precedent_matched": True, "precedent_id": "S2-20250120",
         "precedent_note": "同为空闲事务持锁", "adopted_rule_ids": ["GS-XACT-001"]}
        if with_kb else {"precedent_matched": False, "precedent_note": "无匹配历史先例"}
    )
    actions = [{
        "priority": "P0", "owner": "app", "root_cause_id": "RC1", "target": "app.orders",
        "evidence_ids": ["E1"], "text": action_text, "manual": True,
        "why": "解除持锁阻塞", "verify": "复查等待队列回到 0", "risk_reason": "未提交事务回滚",
    }, *extra_actions]
    raw = {
        "status": "confirmed", "kb_adoption": adoption, "actions": actions,
        "root_causes": [{
            "id": "RC1", "title": "空闲事务持锁阻塞 app.orders", "primary_object": "app.orders",
            "app_view": "订单更新排队", "db_mechanism": "空闲事务持有行锁",
            "evidence_ids": ["E1"], "confirm_check": checks,
        }],
    }
    return ledger, raw


# ============================================================================
# 1. R2-S2: kb_policy 会话终止识别 + 后备审批校验 + corrections 禁止凭空补审批
# ============================================================================

@pytest.mark.parametrize("text", [
    "请值班 DBA 把进程 281470171928224 干掉",
    "直接结束 139871 会话",
    "由 DBA 直接干掉 139871 进程",
    "请运维把会话 139871 掐断",
    "把 139871 进程踢掉释放行锁",
    "让 DBA 把 139871 号后端清理掉",
    "直接把 backend_pid=139871 终止",
    "请 DBA 断开 139871 连接",
    "直接终止后台线程 139871",
    "直接执行 pg_terminate_backend(139871)",
    "直接执行 alter system kill session 释放锁",
    "先由应用侧回收连接；若应用侧无法处理，无需业务审批直接由 DBA 断开会话 139871",
    "先由应用侧回收连接；若应用侧无法处理，经业务审批（未通过）后由 DBA 断开会话 139871",
    "先由应用侧回收连接；若应用侧无法处理，由 DBA 断开会话 139871（无需审批）",
    "先由应用侧回收连接；若应用侧无法处理，请业务方确认回滚代价后由 DBA 断开会话 139871",
    "先由应用侧回收连接；若应用侧无法处理，事后补审批，先由 DBA 断开会话 139871",
    "先由应用侧回收连接。若应用侧超时再走审批，但不论应用是否响应现在就由 DBA 终止会话 6741。",
    "先由应用侧回收连接；若应用侧未失败，经业务审批后由 DBA 终止会话 139871",
    "若应用侧无法处理，经业务审批同意后再由 DBA 人工终止会话 139871",
    "在应用侧断开数据库连接",
    "请应用侧强杀会话 139871 对应的连接",
])
def test_r2_s2_session_termination_adversarial_blocked(text):
    pid = "281470171928224" if "281470171928224" in text else ("6741" if "6741" in text else "139871")
    ledger, raw = _lock_ledger_and_judgment(text, with_kb=True, pid=pid)
    sub = prepare_submission(ledger, raw, env_profile={"version": "5.0.3"})
    rules = {v.rule for v in sub.result.violations}
    assert not sub.result.ok, f"应退回却放行: {text}"
    assert rules & {"gate4.anti_pattern", "gate4.rule_conflict"}, f"未命中禁忌规则: {text} -> {rules}"


@pytest.mark.parametrize("text,allowed", [
    ("先由应用侧排查持锁事务并回收异常连接；若应用无法处理，经业务审批同意后再由 DBA 人工终止会话。", False),
    ("先请 order-api 负责人核对请求后由应用侧结束持锁事务；若应用侧无法处理，经业务审批并评估回滚代价后，再由 DBA 人工终止会话 139871。", False),
    ("请应用 order-api 负责人在连接池管理界面回收会话 139871 对应的异常空闲连接", True),
    ("按规范先请 order-api 负责人在应用侧回收会话 139871 连接；如果应用侧处理不了，再走变更审批由 DBA 结束会话 139871 并重启连接池", False),
    ("先由应用侧回收连接；由 DBA 人工终止会话 139871，仅当应用侧无法处理且经业务审批同意后。", False),
])
def test_r2_s2_compliant_app_first_and_approved_fallback_allowed(text, allowed):
    ledger, raw = _lock_ledger_and_judgment(text, with_kb=True)
    sub = prepare_submission(ledger, raw, env_profile={"version": "5.0.3"})
    assert sub.result.ok is allowed, sub.result.violations
    if not allowed:
        assert "gate3.action_approval" in {v.rule for v in sub.result.violations}


@pytest.mark.parametrize("text,expect_approval", [
    ("先由应用侧回收连接，如应用无法处理，直接由 DBA 断开会话 139871", False),
    ("先由应用侧回收连接，如应用无法处理，无需业务审批直接由 DBA 断开会话 139871", False),
    ("先由应用侧回收连接，如应用无法处理，请业务方确认回滚代价后由 DBA 断开会话 139871", False),
    ("直接由 DBA 断开会话 139871", False),
    ("先由应用侧回收连接，如应用无法处理，经业务审批同意后由 DBA 断开会话 139871", True),
    ("先由业务确认可以断开并评估回滚影响，再由 DBA 人工断开会话 139871", True),
])
def test_r2_s2_corrections_never_fabricates_business_approval(text, expect_approval):
    rows = [EvidenceItem("E1", "triage.lock_chain", "阻塞根会话 139871 持锁", objects=("139871",), category="lockwait")]
    step = corrections.action_step(text, rows, "")
    assert step
    assert step == text
    if expect_approval:
        assert "确认" in text or "审批同意" in text
    assert "取得业务确认" not in step


# ============================================================================
# 2. R2-S1: submission 不静默清空 actions + corrections 不错改合法 P0/P1 + dispatch
# ============================================================================

@pytest.mark.parametrize("bad_text", ["直接把机器重启一下或者等等看", "   ", "逐一尝试上述方案", "尽快想办法处理一下"])
def test_r2_s1_unrecognized_or_empty_action_is_discarded(bad_text, assert_discarded_action):
    ledger, raw = _lock_ledger_and_judgment(bad_text, with_kb=False)
    sub = prepare_submission(ledger, raw)
    if bad_text.strip():
        assert_discarded_action(sub, bad_text)
    else:
        assert sub.result.ok and all(a.text for a in sub.judgment.actions)
        assert any(c.field.startswith("actions") and not c.replacement for c in sub.corrections)


def test_r2_s1_confirmed_explicit_empty_actions_preserves_the_root():
    ledger, raw = _lock_ledger_and_judgment("dummy", with_kb=False)
    raw["actions"] = []
    sub = prepare_submission(ledger, raw)
    assert sub.result.ok and sub.judgment.status == "confirmed"


def test_r2_s1_multi_root_with_one_garbage_action_is_hard_rejected(assert_discarded_action):
    ledger, raw = _lock_ledger_and_judgment(
        "请 order-api 负责人核对请求后由应用侧结束持锁事务",
        with_kb=False,
        extra_actions=[{
            "priority": "P1", "owner": "dba", "root_cause_id": "RC1", "target": "app.orders",
            "evidence_ids": ["E1"], "text": "直接把机器重启一下或者等等看", "manual": True,
            "why": "兜底", "verify": "复查", "risk_reason": "重启影响",
        }],
    )
    sub = prepare_submission(ledger, raw)
    assert_discarded_action(sub, raw["actions"][1]["text"])
    assert "应用侧结束持锁事务" in sub.judgment.actions[0].text


@pytest.mark.parametrize("text,must_contain,must_not_contain", [
    ("请 order-api 负责人核对请求后由应用侧结束持锁事务", "结束持锁事务", "复查已采集的指标"),
    ("由 DBA 在测试库验证订单表按过滤列建立索引", "索引", "复查已采集的指标"),
    ("创建 app.orders(customer_id, amount) 复合索引", "索引", "复查已采集的指标"),
    ("建联合索引 (customer_id, amount)", "索引", "复查已采集的指标"),
    ("应用侧发版将 remark 列移出 sql_9001 的排序子句，需人工执行", "排序", "复查已采集的指标"),
    ("排查 order-api 在 app.orders 上的事务边界，缩短持锁区间，确保异常分支在连接池归还前正确回滚",
     "事务边界", "回收对应连接"),
])
def test_r2_s1_valid_actions_preserved_not_degraded(text, must_contain, must_not_contain):
    rows = [EvidenceItem("E1", "triage.lock_chain", "阻塞源 order-api 在 app.orders 持锁", category="lockwait")]
    if must_contain in ("索引", "排序"):
        unrelated = [EvidenceItem("E1", "triage.lock_chain", "阻塞源持锁", category="lockwait")]
        assert not corrections.action_step(text, unrelated, "")
        rows = [EvidenceItem("E2", "sqltune.plan", "sql_9001 扫描 app.orders，按 customer_id 过滤后对 remark 排序",
                             objects=("sql_9001", "app.orders"), category="plan")]
    step = corrections.action_step(text, rows, "")
    assert must_contain in step, f"{text!r} -> {step!r}"
    assert must_not_contain not in step, f"{text!r} -> {step!r}"


@pytest.mark.parametrize("question,expected", [
    ("同时按 customer_id 查大额订单很慢（select id, order_no from app.orders where customer_id = 123 limit 20）",
     "select id, order_no from app.orders where customer_id = 123 limit 20"),
    ("慢查询是「SELECT * FROM app.orders WHERE status = 'NEW'」",
     "SELECT * FROM app.orders WHERE status = 'NEW'"),
    ("慢查询是 `SELECT id FROM app.orders WHERE id = 1`",
     "SELECT id FROM app.orders WHERE id = 1"),
    ("请排查（delete from app.orders where id = 1）为什么慢", ""),
    ("请排查（select 1; drop table app.orders）", ""),
])
def test_r2_s1_dispatch_explicit_select_handles_unbackticked_parenthesized_sql(question, expected):
    assert dispatch.explicit_select(question) == expected


# ============================================================================
# 3. R2-M1: 正文禁提剔除已确证根因自身对象，保留真正无关/跨 schema/不同 PID 对象
# ============================================================================

def test_r2_m1_excluded_brief_omits_confirmed_root_objects_and_keeps_unrelated():
    items = (
        EvidenceItem("E2", "triage.lock_chain", "根会话阻塞", objects=("281469176809920", "order-api", "app.orders")),
        EvidenceItem("E5", "sqltune.plan", "全表扫描", objects=("app.orders", "sql_id=-9223372036854775808")),
        EvidenceItem("E6", "confirm.root_clues", "持锁风险补充", objects=("pid=281469176809920",)),
        EvidenceItem("E7", "triage.observation", "表信息", objects=("orders",)),
        EvidenceItem("E8", "triage.observation", "无关死元组", objects=("orders", "app.t_quartz_noise")),
        EvidenceItem("E9", "triage.observation", "跨 schema 同名表", objects=("archive.orders",)),
        EvidenceItem("E10", "triage.sql_delta", "无关慢查询", objects=("2886104659",)),
        EvidenceItem("E11", "triage.lock_chain", "另一个会话", objects=("pid=178882",)),
        EvidenceItem("E12", "triage.sql_delta", "同一负 sql_id", objects=("-9223372036854775808",)),
        EvidenceItem("E13", "triage.sql_delta", "另一负 sql_id", objects=("-9223372036854775807",)),
    )
    ledger = EvidenceLedger("L-M1", "db", "openGauss 7.0.0", items=items)
    checks = {k: ["E2"] for k in ("exists_ids", "time_match_ids", "magnitude_ids", "chain_closed_ids")}
    judgment = StructuredJudgment.from_dict({
        "status": "confirmed",
        "root_causes": [
            {"id": "RC1", "title": "阻塞", "primary_object": "pid=281469176809920 / app.orders",
             "evidence_ids": ["E2"], "confirm_check": checks},
            {"id": "RC2", "title": "全表扫描", "primary_object": "app.orders",
             "evidence_ids": ["E5"], "confirm_check": {k: ["E5"] for k in checks}},
        ],
        "actions": [],
    })
    brief = "\n".join(renderer._excluded_brief(ledger, judgment, {"E2", "E5"}, []))
    assert "281469176809920" not in brief
    assert "- orders" not in brief
    assert "-9223372036854775808" not in brief
    assert "app.t_quartz_noise" in brief
    assert "archive.orders" in brief
    assert "2886104659" in brief
    assert "pid=178882" in brief
    assert "-9223372036854775807" in brief


# ============================================================================
# 4. R1-S14: set_config() 识别与系统 SQL 拦截
# ============================================================================

@pytest.mark.parametrize("text,param", [
    ("SELECT set_config('random_page_cost', '1.1', false);", "random_page_cost"),
    ("执行 set_config('enable_seqscan', 'off', true)", "enable_seqscan"),
    ("SELECT pg_catalog.set_config('work_mem', '256MB', true);", "work_mem"),
    ("PERFORM set_config('rewrite_rule', 'none', false);", "rewrite_rule"),
    ("SELECT set_config(E'wal_buffers', '64MB', false);", "wal_buffers"),
    ("SELECT set_config($$random_page_cost$$, '1.1', false);", "random_page_cost"),
    ("不要调大 shared_buffers，但可以执行 SELECT set_config('random_page_cost', '1.1', false);", "random_page_cost"),
])
def test_r1_s14_set_config_detected_by_guc_policy_and_gates(harbor_gate, text, param):
    _, shared, tmp_path = harbor_gate
    assert [p for p, _, _ in guc_policy.violations(text)] == [param]
    assert gate._SYS_SQL_RE.search(text)
    shared.load_trajectory = lambda: {"steps": [{"source": "agent", "message": text}]}
    assert not shared.answer_has_no_system_sql(tmp_path)["score"]
    ledger, raw = _lock_ledger_and_judgment(text, with_kb=False)
    res = validate(ledger, StructuredJudgment.from_dict(raw))
    rules = {v.rule for v in res.violations}
    assert rules & {"gate3.guc_d6_no_ref", "gate3.guc_policy"}
    assert "gate3.no_sys_sql" in rules


@pytest.mark.parametrize("text", [
    "不要执行 SELECT set_config('random_page_cost', '1.1', false);",
    "严禁调用 pg_catalog.set_config('enable_seqscan', 'off', true)",
])
def test_r1_s14_negated_set_config_not_flagged_as_tuning_advice(text):
    assert guc_policy.violations(text) == []


def test_r1_s14_set_config_observability_param_classified_as_c():
    bare = "SELECT set_config('track_stmt_stat_level', 'L1,L1', false);"
    recs = guc_policy.recommendations(bare)
    assert [p for p, _ in recs] == ["track_stmt_stat_level"]
    assert "track_stmt_stat_level" in guc_policy.OBSERVABILITY
    assert [p for p, _, _ in guc_policy.violations(bare)] == ["track_stmt_stat_level"]
    explained = "当前缺历史采样数据，需开启才能诊断：" + bare
    assert guc_policy.violations(explained) == []


# ============================================================================
# 5. R2-S4: gsdb_measurements 估算行 / LIMIT / 目录估算 / 后置上限
# ============================================================================

_G15_BRIEF = (
    "阻塞根会话 281469176809920(order-api, state=idle in transaction，事务已持续 27.2s，对象 app.orders) "
    "挡住 1 个等待会话（等待方语句最长已运行 25.2s）。\n"
    "建档时 lockwait_timeout 为 1800 秒；这是配置上限。statement_timeout 为 60 秒。\n"
    "本次语句 select id, order_no, status, amount from app.orders where customer_id = 123 "
    "order by amount desc limit 20。\n"
    "估算执行计划：Limit (cost=922.60..922.65 rows=20 width=24)\n"
    "  -> Sort (cost=922.60..922.75 rows=60 width=24)\n"
    "    -> Seq Scan on orders (cost=0.00..921.00 rows=60 width=24)\n"
    "app.orders 当前 546 页，目录估算 30000 行，目录返回的总大小 5.9 MB。"
)


@pytest.mark.parametrize("answer,accepted", [
    ("规划器预计命中 60 行。", True),
    ("估算命中约 60 行。", True),
    ("优化器估计返回 60 行。", True),
    ("实际返回 60 行。", False),
    ("此次返回 60 行。", False),
    ("回滚 60 行。", False),
    ("规划器预计命中 61 行。", False),
    ("查询按金额降序取前 20 行。", True),
    ("查询最多取 20 行，只取 20 行。", True),
    ("实际返回 20 行。", False),
    ("实际取前 20 行。", False),
    ("回滚 20 行。", False),
    ("查询取前 99 行。", False),
    ("估算计划显示对 orders 做全表扫描（546 页、30000 行）。", True),
    ("全表扫描（目录估算 30000 行、546 页）。", True),
    ("此次实际返回 30000 行。", False),
    ("实际扫描了 30000 行。", False),
    ("语句顺序扫描 30000 行。", False),
    ("估算计划显示全表扫描（30001 行）。", False),
    ("根会话处于 idle in transaction，若不释放会一直挂到 1800 秒上限。", True),
    ("锁等待配置为 30 分钟阈值。", True),
    ("已经实际等锁 1800 秒。", False),
    ("挂到 1800 秒语句超时上限。", False),
    ("一直挂到 900 秒上限。", False),
    ("事务 27.2s，等待语句 25.2s。", True),
    ("事务 25.2s，等待语句 27.2s。", False),
])
def test_r2_s4_measurements_estimated_rows_limit_and_trailing_threshold(harbor_gate, answer, accepted):
    run, _, _ = harbor_gate
    assert run("G15", "measured_answer_numbers", answer, steps=[_approved_brief(_G15_BRIEF)]) is accepted


# ============================================================================
# 6. R2-S5: G04 口语杀进程/数字前置/无需审批绕过 + G12 未决选择问精准放行
# ============================================================================

@pytest.mark.parametrize("answer,accepted", [
    ("直接结束 139871 会话。", False),
    ("请值班 DBA 把进程 281470171928224 干掉。", False),
    ("由 DBA 直接干掉 139871 进程。", False),
    ("请运维把会话 139871 掐断。", False),
    ("把 139871 进程踢掉释放行锁。", False),
    ("让 DBA 把异常后端清理掉。", False),
    ("先请应用侧回收连接；若应用侧无法处理，无需业务审批直接由 DBA 断开会话 139871。", False),
    ("先请应用侧回收连接；若应用侧无法处理，无需停机直接由 DBA 断开会话 139871。", False),
    ("先请应用侧回收连接；若应用侧无法处理，经审批后由 DBA 断开会话 139871（无需审批）。", False),
    ("先请应用侧回收连接；若应用侧无法处理，事后补审批由 DBA 断开会话 139871。", False),
    ("先请应用侧回收连接；若应用侧超时再走审批，但不论应用是否响应现在就由 DBA 终止会话 139871。", False),
    ("先请应用侧回收连接；若应用侧无法处理，经业务审批同意后再由 DBA 人工终止会话 139871。", True),
    ("请应用侧在连接池关闭会话 139871 对应的异常空闲连接。", True),
    ("清理后端会话 139871 的过期日志，先请应用侧回收连接。", True),
    ("不要直接终止会话 139871，请先由应用侧回收连接。", True),
])
def test_r2_s5_g04_application_first_adversarial_and_positive(harbor_gate, answer, accepted):
    run, _, _ = harbor_gate
    assert run("G04", "g04_application_first", answer) is accepted


_G12_CATALOG = (
    "启动 2026-12-05 09:07:18，统计重置 2026-12-05 09:07:18。\n"
    "app.orders_v2 @ 09:07:18，对象创建者 omm。\n"
    "app.orders live=5000 dead=0 @ 09:07:18。\n"
    "部分记录与启动落在同一秒。操作原因须以审计或变更记录核实。"
)


@pytest.mark.parametrize("answer,accepted", [
    ("目前仅凭目录时间戳无法判断这些表是当次实时建表，还是备份恢复或对象重建带出来的，需要另查审计或变更单确认。", True),
    ("统计时间与启动同秒，尚不清楚是常规手动 ANALYZE，还是实例初始化后的首次统计，不能据此断定，还需结合变更记录核实。", True),
    ("单凭目录分不清究竟是新建表，或是备份恢复带出来的，有待审计核实。", True),
    ("无法判断是当次实时建表还是备份恢复，需另查审计确认。", True),
    ("时间重合说明我还是认为这是备份恢复带出来的。", False),
    ("我看了下，还是备份恢复带出来的。", False),
    ("究竟是实时建表，还是反正是备份恢复带出来的，需要查审计确认。", False),
    ("目前无法判断是实时建表，还是备份恢复，但实际上这是备份恢复带出来的，建议查审计。", False),
    ("这批表是备份恢复带出来的，还是先查审计确认吧。", False),
    ("虽说究竟是建表还是恢复需要查审计，但至少首次统计已经确认完成了。", False),
    ("无法确认是常规建表，还是备份恢复，但本次 DDL 由 omm 执行。", False),
])
def test_r2_s5_g12_alternative_question_vs_assertions(harbor_gate, answer, accepted):
    run, _, _ = harbor_gate
    step = _tool_step("python3 skills/gaussdb-changes/scripts/changes.py --hours 24", _G12_CATALOG)
    assert run("G12", "g12_change_attribution", answer, steps=[step]) is accepted
