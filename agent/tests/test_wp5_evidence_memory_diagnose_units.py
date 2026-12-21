"""WP5 单元测试:通用证据台账、五道硬校验证据门(含 D3/D6)、单根因渲染、实例记忆与 D8 双层豁免、主诊 CLI 与 ops_cache 并发安全。"""
from __future__ import annotations

import concurrent.futures
import importlib.util
import json
import os
import pathlib
import stat
import sys
import time
from dataclasses import replace
from typing import Any, Dict, List, Optional

import pytest
import yaml

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.evidence import (  # noqa: E402
    DEFAULT_RENDER_DEADLINE_S,
    MAX_BRANCH_BYTES,
    EvidenceItem,
    EvidenceLedger,
    StructuredJudgment,
    append_items,
    build_pack,
    from_triage_pack,
    is_past_render_deadline,
    load_latest,
    load_ledger,
    merge_branch_results,
    parse_branch_result,
    render_degraded_inconclusive,
    render_judgment,
    render_trace,
    save_ledger,
    save_pack,
    validate,
    with_retry_count,
)
from common.grmp import ops_cache  # noqa: E402
from common.kb import catalog as kbcatalog  # noqa: E402
from common.memory import (  # noqa: E402
    ACTION_ENFORCE,
    ACTION_EXEMPT,
    SOURCE_LOCAL,
    SOURCE_SHARED,
    Exemption,
    add_local_exemption,
    effective_exemptions,
    filter_exempted,
    load_memory,
    merge_exemptions,
    record_baseline_snapshot,
    record_conclusion,
    remove_local_exemption,
    render_exemption_template,
)
from common.triage import pack as tpack  # noqa: E402
from common.triage import time_model as tmodel  # noqa: E402
from common import timeline as tl  # noqa: E402


def _load_diagnose_module():
    path = _ROOT / "skills" / "gaussdb-diagnose" / "scripts" / "diagnose.py"
    spec = importlib.util.spec_from_file_location("wp5_diagnose_cli", str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_ledger(
    *,
    retry_count: int = 0,
    started_at: Optional[float] = None,
    kb_hits: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    extra_items: tuple = (),
) -> EvidenceLedger:
    base_items = (
        EvidenceItem(
            id="E1", source="triage.time_model", kind="measured", category="time_model",
            metric="LOCK_EVENT", value=78.5, contribution_pct=78.5,
            summary="主等待类 LOCK_EVENT 占比 78.5%，拐点 10:02:00", confirmed=True,
        ),
        EvidenceItem(
            id="E2", source="triage.lock_chain", kind="measured", category="lockwait",
            metric="waiters", value=24, objects=("pid=1001", "orders", "payment-callback-service"),
            summary="根会话 pid=1001 处于 idle in transaction，持有 3 个写锁（RowExclusiveLock），阻塞 24 个会话；应用日志记录 payment-callback-service 在事务内调用外部 RPC 超时", confirmed=True,
        ),
        EvidenceItem(
            id="E3", source="triage.sql_delta", kind="measured", category="sql_delta",
            metric="db_time", value=12000, contribution_pct=35.0, objects=("sql_8899",),
            summary="报表语句 sql_8899 在 orders 上全表扫描，过滤列无索引，耗时增幅 35%", ts="10:02:00", confirmed=True,
        ),
        EvidenceItem(
            id="E4", source="model.guess", kind="inferred", category="guess",
            summary="猜测网络抖动引起事务未提交", confirmed=True,
        ),
        EvidenceItem(
            id="E5", source="triage.pending", kind="measured", category="pending",
            summary="未确认待复核记录", confirmed=False,
        ),
    ) + extra_items
    return EvidenceLedger(
        ledger_id="L-20261204-100500",
        instance_key="inst1__appdb",
        env_summary="GaussDB 505.2(集中式/A模式) 主库",
        eval_window={"begin": "10:00", "end": "10:10", "mode": "window"},
        started_at=time.time() if started_at is None else started_at,
        items=base_items,
        kb_hits=kb_hits or {"precedents": [], "rules": [], "runbooks": [], "defects": [], "docs": []},
        retry_count=retry_count,
    )


def _confirmed_lock_actions():
    return [
        {
            "priority": "P0",
            "owner": "dba",
            "root_cause_id": "RC1",
            "text": "与业务确认后由 DBA 断开阻塞根会话 pid=1001 以恢复排队写入",
            "target": "pid=1001",
            "kind": "结束会话", "executor": "DBA", "approval": "需要且已取得",
            "why": "释放该空闲事务持有的行锁即可立即放行下游排队请求",
            "verify": "等锁会话数回到 0",
            "evidence_ids": ["E2"],
            "manual": True,
            "risk": {
                "level": "中",
                "lock_level": "释放 3 个写锁",
                "est_duration": "5–15 秒",
                "rollback_cost": "未提交修改回滚",
                "replication_impact": "低",
            },
        },
        {
            "priority": "P1",
            "owner": "app",
            "root_cause_id": "RC1",
            "text": "将外部 RPC 调用移出数据库事务边界并缩短事务持有时间",
            "target": "payment-callback-service",
            "why": "缩短持锁事务可减少后续更新排队",
            "verify": "复查更新时的锁等待",
            "risk_reason": "调整事务边界需要回归验证",
            "evidence_ids": ["E2"],
            "manual": True,
        },
    ]


def _valid_confirmed_dict(**overrides: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "status": "confirmed",
        "root_cause": {
            "title": "订单支付批处理长事务持锁未提交引发大面积行锁阻塞",
            "app_view": "支付回调服务在事务中调用外部 RPC 超时未提交，导致 orders 表热点行持续持锁。",
            "db_mechanism": "根会话 pid=1001 持有 RowExclusiveLock 并停留在 idle in transaction，导致 24 个并发更新排队等待。",
            "primary_object": "pid=1001 / orders",
            "evidence_ids": ["E1", "E2"],
            "confirm_check": {
                "exists_ids": ["E2"],
                "time_match_ids": ["E1"],
                "magnitude_ids": ["E1"],
                "chain_closed_ids": ["E2"],
            },
        },
        "kb_adoption": {
            "precedent_matched": False,
            "precedent_note": "本地知识库无匹配历史先例",
        },
        "actions": _confirmed_lock_actions(),
        "investigation_trace": {
            "triage_summary": "主等待类 LOCK_EVENT 78.5%",
            "branches_run": ["B1:gaussdb-lockwait"],
            "excluded": [
                {"hypothesis": "磁盘 IO 瓶颈", "evidence_id": "E1", "reason": "IO 等待占比不足 2%"},
            ],
        },
        "followups": [
            {"kind": "lockwait", "target": "pid=1001", "baseline_metric": "waiters", "baseline_value": 24},
        ],
    }
    base.update(overrides)
    return base


def _make_catalog(entries: List[kbcatalog.Entry]) -> kbcatalog.Catalog:
    return kbcatalog.Catalog(entries=tuple(entries), topics=())


# ================================================================ 1. 证据台账与分支合并

def test_ledger_from_triage_pack_and_atomic_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    pack = tpack.TriagePack(
        pack_id="P-01",
        instance_key="db1__biz",
        env_summary="GaussDB 505.2",
        eval_window={"begin": "now", "end": "now"},
        started_at=1700000000.0,
        elapsed_s=2.3,
        reliability=tl.ReliabilityInfo(warnings=("统计已重置",)),
        time_model=tmodel.TimeModelSummary(dominant_wait_class="LOCK_EVENT", dominant_pct=80.0),
        evidence=(tpack.TriageEvidence(id="E1", source="triage", category="lock", summary="阻塞 10 会话"),),
        skipped_items=("diag.sql_plan_drift: 跳过",),
    )
    ledger = from_triage_pack(pack, triage_summary="首诊摘要")
    assert ledger.started_at == 1700000000.0
    assert ledger.items[0].id == "E1"
    assert ledger.skipped_items == ("diag.sql_plan_drift: 跳过",)
    saved = save_ledger(ledger)
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    reloaded = load_ledger("latest", instance_key="db1__biz")
    assert reloaded.ledger_id == "P-01" and reloaded.items[0].summary == "阻塞 10 会话"


def test_ledger_append_items_assigns_monotonic_ids():
    ledger = _make_ledger()
    updated = append_items(ledger, [
        EvidenceItem(id="", source="confirm", summary="补充确认1"),
        EvidenceItem(id="E1", source="confirm", summary="撞号自动续编"),
    ])
    assert len(ledger.items) == 5
    assert [it.id for it in updated.items[-2:]] == ["E6", "E7"]


def test_branch_result_under_limit_not_truncated():
    raw = {
        "branch_id": "B1",
        "skill": "gaussdb-lockwait",
        "status": "ok",
        "hypothesis_verdict": "supported",
        "summary": "根会话 pid=1001 持锁 120s",
        "evidence": [{"source": "lockwait", "summary": "阻塞 12 会话"}],
    }
    br = parse_branch_result(raw)
    assert not br.truncated
    assert br.branch_id == "B1" and len(br.evidence) == 1


def test_branch_result_over_1kb_is_hard_truncated():
    raw = {
        "branch_id": "B2",
        "skill": "gaussdb-sqltune",
        "status": "ok",
        "hypothesis_verdict": "supported",
        "summary": "超长摘要" * 400,
        "evidence": [{"source": "sqltune", "summary": "证据明细" * 200} for _ in range(10)],
    }
    br = parse_branch_result(raw)
    assert br.truncated is True
    assert br.raw_bytes > MAX_BRANCH_BYTES
    serialized = json.dumps(br.to_dict(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(serialized) <= MAX_BRANCH_BYTES


def test_merge_branch_results_merges_branches_and_evidence():
    ledger = _make_ledger()
    merged = merge_branch_results(ledger, [
        {"branch_id": "B1", "skill": "gaussdb-lockwait", "summary": "确认锁源",
         "evidence": [{"summary": "根会话应用为 pay-svc", "category": "lockwait"}]},
        {"branch_id": "B2", "skill": "gaussdb-changes", "summary": "无 DDL",
         "evidence": [{"summary": "近 24h 无 DDL", "category": "change"}]},
    ])
    assert len(merged.branches) == 2
    assert len(merged.items) == len(ledger.items) + 2
    assert merged.items[-1].id == "E7"


def test_ledger_retention_caps_at_30_files(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    for i in range(34):
        led = EvidenceLedger(ledger_id=f"L-{i:03d}", instance_key="cap__db", env_summary="x")
        p = save_ledger(led)
        os.utime(p, (1700000000 + i, 1700000000 + i))
    root = tmp_path / "evidence" / "cap__db"
    non_latest = [p for p in root.glob("*.json") if p.name != "latest.json"]
    assert len(non_latest) == 30


# ================================================================ 2. 证据门 — 门 1 & 门 2

def test_gate_passes_clean_confirmed_judgment():
    res = validate(_make_ledger(), StructuredJudgment.from_dict(_valid_confirmed_dict()))
    assert res.ok and res.violations == () and not res.must_degrade
    old = _valid_confirmed_dict()
    for field in ("kind", "executor", "approval"):
        old["actions"][0].pop(field)
    assert "gate3.action_approval" in {v.rule for v in validate(_make_ledger(), StructuredJudgment.from_dict(old)).violations}


def test_gate1_rejects_invalid_status():
    res = validate(_make_ledger(), StructuredJudgment.from_dict({"status": "maybe"}))
    assert not res.ok and any(v.rule == "gate1.status" for v in res.violations)


@pytest.mark.parametrize("bad_title", [
    "可能原因 1：锁等待；可能原因 2：CPU 不足",
    "候选原因包括慢 SQL 与表膨胀",
    "可能是长事务也可能是网络抖动",
    "原因可能是表膨胀导致",
])
def test_gate1_rejects_candidate_list_wording(bad_title):
    data = _valid_confirmed_dict()
    data["root_cause"]["title"] = bad_title
    res = validate(_make_ledger(), StructuredJudgment.from_dict(data))
    assert not res.ok and any(v.rule == "gate1.no_candidate_list" for v in res.violations)


def _independent_lock_and_scan():
    return {
        "status": "confirmed",
        "root_causes": [
            {
                "id": "RC1",
                "title": "根会话 pid=1001 空闲事务持锁阻塞 orders 更新",
                "primary_object": "pid=1001 / orders",
                "impact": "导致 24 个并发更新排队（占比约 78%）",
                "app_view": "支付回调事务未提交",
                "db_mechanism": "RowExclusiveLock 阻塞后续行更新",
                "evidence_ids": ["E1", "E2"],
                "confirm_check": {"exists_ids": ["E2"], "time_match_ids": ["E1"], "magnitude_ids": ["E1"], "chain_closed_ids": ["E2"]},
            },
            {
                "id": "RC2",
                "title": "订单查询语句 sql_8899 缺索引导致全表扫描",
                "primary_object": "sql_8899 / orders",
                "impact": "该语句耗时增幅 35%",
                "app_view": "订单列表按 customer_id 查询无索引",
                "db_mechanism": "全表扫描放大单次耗时与 IO",
                "evidence_ids": ["E3"],
                "confirm_check": {"exists_ids": ["E3"], "time_match_ids": ["E3"], "magnitude_ids": ["E3"], "chain_closed_ids": ["E3"]},
            },
        ],
        "kb_adoption": {"precedent_matched": False, "precedent_note": "本地知识库无匹配先例"},
        "actions": [
            {"priority": "P0", "owner": "dba", "root_cause_id": "RC1", "text": "与业务确认后由 DBA 断开 pid=1001", "evidence_ids": ["E2"], "manual": True},
            {"priority": "P1", "owner": "dba", "root_cause_id": "RC2", "text": "在 orders(customer_id) 在线建索引", "evidence_ids": ["E3"], "manual": True},
        ],
    }


def test_gate1_allows_multiple_confirmed_root_causes_and_enforces_four_conditions_and_action_link():
    multi_ok = _independent_lock_and_scan()
    multi_ok["actions"][0].update(why="释放行锁", verify="复查写入等待", risk_reason="未提交修改会回滚")
    multi_ok["actions"][1].update(why="减少扫描", verify="复查查询计划", risk_reason="索引占用空间")
    assert not validate(_make_ledger(), StructuredJudgment.from_dict(multi_ok)).ok
    multi_ok["actions"][0].update(kind="结束会话", target="pid=1001", executor="DBA", approval="需要且已取得")
    res_ok = validate(_make_ledger(), StructuredJudgment.from_dict(multi_ok))
    assert res_ok.ok, [v.to_dict() for v in res_ok.violations]

    # 第二个根因缺少确证四条件 -> 退回
    bad_rc2 = json.loads(json.dumps(multi_ok))
    bad_rc2["root_causes"][1]["confirm_check"]["chain_closed_ids"] = []
    r1 = validate(_make_ledger(), StructuredJudgment.from_dict(bad_rc2))
    assert not r1.ok and any(v.rule == "gate2.four_conditions" for v in r1.violations)

    # 未指明根因时，实测记录须唯一对应一个根因。
    bad_link = json.loads(json.dumps(multi_ok))
    bad_link["actions"][1]["root_cause_id"] = ""
    r2 = validate(_make_ledger(), StructuredJudgment.from_dict(bad_link))
    assert r2.ok
    bad_link["actions"][1]["evidence_ids"] = []
    r3 = validate(_make_ledger(), StructuredJudgment.from_dict(bad_link))
    assert any(v.rule == "gate3.action_unlinked_root" for v in r3.violations)


def test_gate1_secondary_cause_requires_measured_evidence_without_30pct_cap():
    ok_data = _valid_confirmed_dict(secondary_cause={
        "title": "热点订单查询索引缺失导致全表扫描", "contribution_pct": 18.0, "evidence_ids": ["E3"],
    })
    # 单报一个比例仍不可确证；保留这个旧输入作为反例。
    assert not validate(_make_ledger(), StructuredJudgment.from_dict(ok_data)).ok
    ok_data["secondary_cause"].update(primary_object="sql_8899", app_view="报表变慢", db_mechanism="全表扫描",
                                      confirm_check={k: ["E3"] for k in ok_data["root_cause"]["confirm_check"]})
    ledger = _make_ledger()
    ledger = replace(ledger, items=tuple(replace(it, contribution_pct=18.0) if it.id == "E3" else it
                                         for it in ledger.items))
    assert validate(ledger, StructuredJudgment.from_dict(ok_data)).ok
    ok_data["actions"].append({**ok_data["actions"][1], "root_cause_id": "RC2", "text": "复查报表执行计划",
        "target": "sql_8899", "evidence_ids": ["E3"], "why": "观察扫描耗时", "verify": "复核报表耗时"})
    assert validate(ledger, StructuredJudgment.from_dict(ok_data)).ok

    inferred_ev = _valid_confirmed_dict(secondary_cause={
        "title": "猜测诱因", "contribution_pct": 40.0, "evidence_ids": ["E4"],
    })
    r2 = validate(_make_ledger(), StructuredJudgment.from_dict(inferred_ev))
    assert not r2.ok and any(v.rule == "gate1.secondary_evidence" for v in r2.violations)


def test_gate1_inconclusive_rules_and_limits():
    good = StructuredJudgment.from_dict({
        "status": "inconclusive",
        "inconclusive": {
            "confirmed_so_far": "已确认 LOCK_EVENT 占比 78.5%",
            "missing_evidence": "根会话 pid=1001 对应应用侧调用栈",
            "next_step": "调用 confirm --pid 1001 补查事务内历史语句",
        },
        "kb_adoption": {"precedent_matched": False, "precedent_note": "无匹配先例"},
        "actions": [{"priority": "P2", "owner": "dba", "text": "补查根会话事务明细"}],
    })
    assert validate(_make_ledger(), good).ok

    bad = StructuredJudgment.from_dict({
        "status": "inconclusive",
        "inconclusive": {"confirmed_so_far": "已查", "missing_evidence": "", "next_step": "再查"},
        "kb_adoption": {"precedent_matched": False, "precedent_note": "无匹配先例"},
        "actions": [
            {"priority": "P0", "owner": "dba", "text": "断开会话", "evidence_ids": ["E2"]},
            {"priority": "P2", "owner": "app", "text": "第二步"},
        ],
    })
    res = validate(_make_ledger(), bad)
    rules = {v.rule for v in res.violations}
    assert "gate1.inconclusive_fields" in rules
    assert "gate1.inconclusive_no_high" in rules
    assert "gate1.inconclusive_one_step" in rules


def test_gate1_db_normal_diag_no_observations_and_health_observations_cap():
    good = StructuredJudgment.from_dict({
        "status": "db_normal",
        "db_normal": {"summary": "DB_TIME 低于基线且无阻塞与慢 SQL", "handoff_direction": "排查网关与应用侧超时"},
        "kb_adoption": {"precedent_matched": False, "precedent_note": "无匹配先例"},
    })
    assert validate(_make_ledger(), good).ok

    # 诊断类附带无关观察项必须拦截
    diag_with_obs = _valid_confirmed_dict(observations=[{"metric": "t_quartz 死元组", "value": "10000"}])
    res_diag = validate(_make_ledger(), StructuredJudgment.from_dict(diag_with_obs))
    assert any(v.rule == "gate1.diag_no_unrelated_observations" for v in res_diag.violations)

    # 健康检查允许观察项，但超过 5 条仍拦截
    too_many_health_obs = StructuredJudgment.from_dict({
        "status": "healthy",
        "kb_adoption": {"precedent_matched": False, "precedent_note": "巡检正常"},
        "observations": [{"metric": f"m{i}", "value": "1"} for i in range(6)],
    })
    res_h = validate(_make_ledger(), too_many_health_obs)
    assert any(v.rule == "gate1.observations_cap" for v in res_h.violations)


def test_gate2_missing_any_of_four_conditions_is_rejected():
    for missing_key in ("exists_ids", "time_match_ids", "magnitude_ids", "chain_closed_ids"):
        data = _valid_confirmed_dict()
        data["root_cause"]["confirm_check"][missing_key] = []
        res = validate(_make_ledger(), StructuredJudgment.from_dict(data))
        assert not res.ok and any(v.rule == "gate2.four_conditions" for v in res.violations)


@pytest.mark.parametrize("bad_eid", ["E99", "E4", "E5"])
def test_gate2_rejects_missing_inferred_or_unconfirmed_evidence(bad_eid):
    data = _valid_confirmed_dict()
    data["root_cause"]["confirm_check"]["chain_closed_ids"] = [bad_eid]
    res = validate(_make_ledger(), StructuredJudgment.from_dict(data))
    assert not res.ok and any(v.rule == "gate2.measured_only" for v in res.violations)


# ================================================================ 3. 证据门 — 门 3 与 D6 四条件

def test_gate3_allows_more_than_three_linked_actions_and_blocks_bad_root_id():
    # 第十节取消 P0+P1<=3 数量死上限，只要均挂钩已确证根因并引实测证据即放行
    data = _valid_confirmed_dict(actions=[
        {"priority": "P1", "owner": "dba", "root_cause_id": "RC1", "text": step, "evidence_ids": ["E2"],
         "why": "缩短持锁时间", "verify": "复查阻塞链", "risk_reason": "需要协调应用变更", "manual": True}
        for step in ("定位持锁请求", "核对事务边界", "补齐异常回滚", "复核等待链")
    ])
    res_ok = validate(_make_ledger(), StructuredJudgment.from_dict(data))
    assert res_ok.ok, [v.to_dict() for v in res_ok.violations]

    # 挂钩不存在的根因编号 -> 拦截
    bad_ref = _valid_confirmed_dict(actions=[
        {"priority": "P0", "owner": "dba", "root_cause_id": "RC9", "text": "断开会话", "evidence_ids": ["E2"], "manual": True},
    ])
    res_bad = validate(_make_ledger(), StructuredJudgment.from_dict(bad_ref))
    assert any(v.rule == "gate3.action_unlinked_root" for v in res_bad.violations)


def test_gate3_rejects_obs_switch_and_sys_sql_in_high_actions():
    data = _valid_confirmed_dict(actions=[
        {"priority": "P1", "owner": "ops", "text": "需运维开启 track_stmt_stat_level 采集慢语句", "evidence_ids": ["E1"]},
        {"priority": "P0", "owner": "dba", "text": "执行 SELECT * FROM pg_stat_activity 核对会话", "evidence_ids": ["E2"]},
    ])
    res = validate(_make_ledger(), StructuredJudgment.from_dict(data))
    rules = {v.rule for v in res.violations}
    assert "gate3.no_obs_switch_in_high" in rules
    assert "gate3.no_sys_sql" in rules


def test_gate3_static_guc_policy_violation_still_blocked():
    data = _valid_confirmed_dict(actions=[
        {"priority": "P1", "owner": "ops", "text": "将 max_connections 调大到 5000", "evidence_ids": ["E1"]},
    ])
    res = validate(_make_ledger(), StructuredJudgment.from_dict(data))
    assert any(v.rule == "gate3.guc_policy" for v in res.violations)


def test_gate3_d6_unlisted_param_allowed_when_all_four_conditions_met():
    case_entry = kbcatalog.Entry(
        id="S1-20261001-PAY-01",
        type="case",
        title="开启 enable_nestloop 导致大表嵌套循环慢",
        summary="经验证在 505.2 版本上针对该报表语句评估调整 enable_nestloop 有效",
        file="cases/S1-20261001-PAY-01.md",
        verification="已确认",
        meta={
            "conclusion": "已确认",
            "versions": ["505.2"],
            "action_conditions": ["仅限报表批次会话", "需在业务低峰验证执行计划"],
            "expires_at": "2028-12-31",
        },
    )
    cat = _make_catalog([case_entry])
    data = _valid_confirmed_dict(actions=[
        {
            "priority": "P1",
            "owner": "dba",
            "text": "按先例在报表会话评估关闭 enable_nestloop 规避错误嵌套循环",
            "target": "report-batch",
            "evidence_ids": ["E3"],
            "manual": True,
            "kb_ref_id": "S1-20261001-PAY-01",
            "kb_conditions": ["仅限报表批次会话", "需在业务低峰验证执行计划"],
        }
    ])
    data["root_cause"] = {"title": "报表语句扫描耗时", "primary_object": "sql_8899",
                          "db_mechanism": "报表执行计划扫描 orders", "app_view": "报表执行变慢",
                          "evidence_ids": ["E3"], "confirm_check": {k: ["E3"] for k in data["root_cause"]["confirm_check"]}}
    data["actions"][0].update(root_cause_id="RC1", target="sql_8899", why="验证替代的计划",
                              verify="复核报表耗时", risk_reason="改变会话内其他查询的执行计划")
    args = dict(env_profile={"version": "505.2.1"}, catalog=cat, today="2026-12-04")
    assert not validate(_make_ledger(), StructuredJudgment.from_dict(data), **args).ok
    data["actions"][0].update(kind="调参数", target="enable_nestloop", executor="DBA", approval="需要且已取得")
    res = validate(
        _make_ledger(), StructuredJudgment.from_dict(data),
        env_profile={"version": "505.2.1"}, catalog=cat, today="2026-12-04",
    )
    assert res.ok, [v.to_dict() for v in res.violations]


def test_gate3_d6_blocks_model_invented_unlisted_param_without_kb_ref():
    data = _valid_confirmed_dict(actions=[
        {"priority": "P1", "owner": "dba", "text": "建议调大 shared_buffers 提升缓存命中", "evidence_ids": ["E1"], "manual": True},
    ])
    res = validate(_make_ledger(), StructuredJudgment.from_dict(data), env_profile={"version": "505.2"})
    assert any(v.rule == "gate3.guc_d6_no_ref" for v in res.violations)


def test_gate3_d6_blocks_official_docset_unconfirmed_superseded_expired_version_mismatch_and_missing_conds():
    # 1) 官方文档集 docset
    doc_entry = kbcatalog.Entry(
        id="PROD-505-001", type="product", title="shared_buffers 参数说明", summary="shared_buffers",
        file="docsets/g505/PROD-505-001.md", meta={"docset": "g505", "versions": "505.2"},
    )
    # 2) 推测案例
    spec_case = kbcatalog.Entry(
        id="S2-20261002-PAY-02", type="case", title="shared_buffers 推测案例", summary="shared_buffers",
        file="cases/S2.md", verification="推测", meta={"conclusion": "推测", "versions": "505.2"},
    )
    # 3) 已被取代案例
    sup_case = kbcatalog.Entry(
        id="S1-20250101-PAY-03", type="case", title="shared_buffers 旧做法", summary="shared_buffers",
        file="cases/S3.md", verification="已确认",
        meta={"conclusion": "已确认", "versions": "505.2", "superseded": [{"action": "调大"}], "current": 0},
    )
    # 4) 已过期案例
    exp_case = kbcatalog.Entry(
        id="S1-20250201-PAY-04", type="case", title="shared_buffers 过期做法", summary="shared_buffers",
        file="cases/S4.md", verification="已确认",
        meta={"conclusion": "已确认", "versions": "505.2", "expires_at": "2026-01-01"},
    )
    # 5) 版本不匹配(仅 503.*, 当前 505.2)
    ver_case = kbcatalog.Entry(
        id="S1-20260301-PAY-05", type="case", title="shared_buffers 503 先例", summary="shared_buffers",
        file="cases/S5.md", verification="已确认",
        meta={"conclusion": "已确认", "versions": "503.*"},
    )
    # 6) 合法条目但缺 manual / conditions / 参数无关
    good_norm = kbcatalog.Entry(
        id="GS-MEM-009", type="norm", title="shared_buffers 调整规范", summary="shared_buffers 仅限停机窗口调整",
        file="rules/mem.yaml", meta={"versions": "505.*", "action_conditions": ["仅限停机窗口执行"]},
    )
    unrelated = kbcatalog.Entry(
        id="GS-LCK-001", type="norm", title="锁超时规范", summary="缩短业务事务时长",
        file="rules/lck.yaml", meta={"versions": "505.*"},
    )
    cat = _make_catalog([doc_entry, spec_case, sup_case, exp_case, ver_case, good_norm, unrelated])

    cases = [
        ("PROD-505-001", True, ["停机窗口"], "gate3.guc_d6_source"),
        ("S2-20261002-PAY-02", True, ["停机窗口"], "gate3.guc_d6_unconfirmed_case"),
        ("S1-20250101-PAY-03", True, ["停机窗口"], "gate3.guc_d6_superseded"),
        ("S1-20250201-PAY-04", True, ["停机窗口"], "gate3.guc_d6_expired"),
        ("S1-20260301-PAY-05", True, ["停机窗口"], "gate3.guc_d6_version_mismatch"),
        ("GS-MEM-009", False, ["仅限停机窗口执行"], "gate3.guc_d6_manual_required"),
        ("GS-MEM-009", True, [], "gate3.guc_d6_conditions_missing"),
        ("GS-LCK-001", True, ["仅限停机窗口执行"], "gate3.guc_d6_param_unrelated"),
    ]
    for ref_id, manual, conds, expected_rule in cases:
        data = _valid_confirmed_dict(actions=[{
            "priority": "P1", "owner": "dba",
            "text": "调整 shared_buffers 缓解缓存抖动",
            "evidence_ids": ["E1"], "manual": manual,
            "kb_ref_id": ref_id, "kb_conditions": conds,
        }])
        res = validate(
            _make_ledger(), StructuredJudgment.from_dict(data),
            env_profile={"version": "505.2"}, catalog=cat, today="2026-12-04",
        )
        assert any(v.rule == expected_rule for v in res.violations), f"{ref_id} 未触发 {expected_rule}: {res.violations}"


# ================================================================ 4. 证据门 — 门 4 & 门 5

def test_gate4_high_score_precedent_not_adopted_requires_reason():
    ledger = _make_ledger(kb_hits={
        "precedents": [{"id": "S1-20260901-PAY-01", "conclusion": "已确认", "score": 0.82, "anti_patterns": [],
                        "distinguishing_evidence": "持锁会话 state=active"}],
        "rules": [], "runbooks": [], "defects": [], "docs": [],
    })
    res = validate(ledger, StructuredJudgment.from_dict(_valid_confirmed_dict()))
    assert any(v.rule == "gate4.precedent_not_adopted" for v in res.violations)

    data_ok = _valid_confirmed_dict()
    data_ok["kb_adoption"]["not_adopted_reason"] = "本例为外部 RPC 挂起所致，与先例批量作业锁冲突场景不同"
    assert not validate(ledger, StructuredJudgment.from_dict(data_ok)).ok
    data_ok["kb_adoption"].update(not_adopted_reason="实测持锁会话为 idle in transaction",
                                  rejected_precedent_evidence_ids=["E2"])
    assert validate(ledger, StructuredJudgment.from_dict(data_ok)).ok


def test_gate4_mandatory_rule_not_adopted_requires_reason():
    ledger = _make_ledger(kb_hits={
        "precedents": [],
        "rules": [{"id": "GS-OPS-001", "severity": "强制", "title": "禁止高峰执行大表 DDL"}],
        "runbooks": [], "defects": [], "docs": [],
    })
    res = validate(ledger, StructuredJudgment.from_dict(_valid_confirmed_dict()))
    assert any(v.rule == "gate4.rule_not_adopted" for v in res.violations)


def test_gate4_anti_pattern_blocks_unless_refuted_with_measured_evidence():
    ledger = _make_ledger(kb_hits={
        "precedents": [{
            "id": "S1-20260901-PAY-09", "conclusion": "已确认", "score": 0.85,
            "anti_patterns": ["禁止业务高峰执行 VACUUM FULL"],
        }],
        "rules": [], "runbooks": [], "defects": [], "docs": [],
    })
    data = _valid_confirmed_dict()
    data["kb_adoption"] = {"precedent_matched": True, "precedent_id": "S1-20260901-PAY-09", "precedent_note": "命中先例"}
    data["actions"] = [{
        "priority": "P1", "owner": "dba",
        "text": "建议立即对 orders 执行 VACUUM FULL 回收空间",
        "evidence_ids": ["E2"], "manual": True,
    }]
    data["actions"][0].update(root_cause_id="RC1", why="回收表空间", verify="核对表体积",
                              risk_reason="维护期间会阻塞写入")
    res = validate(ledger, StructuredJudgment.from_dict(data))
    assert any(v.rule == "gate4.anti_pattern" for v in res.violations)

    # 维护时段可以区分先例，清理对象仍需有死元组的实测依据。
    data["kb_adoption"] = {
        "precedent_matched": False,
        "precedent_note": "已证伪该先例",
        "not_adopted_reason": "当前实测已处于停机维护窗，非业务高峰",
        "rejected_precedent_evidence_ids": ["E1"],
    }
    assert not validate(ledger, StructuredJudgment.from_dict(data)).ok
    ledger = append_items(ledger, [EvidenceItem("", "维护记录", "当前为停机维护窗", metric="window", value="停机维护窗")])
    data["kb_adoption"]["rejected_precedent_evidence_ids"] = [ledger.items[-1].id]
    result = validate(ledger, StructuredJudgment.from_dict(data))
    assert {v.rule for v in result.violations} == {"gate3.action_scope"}
    measured = EvidenceItem("E8", "表巡检", "10:02 orders 的死元组膨胀导致扫描耗时 8 秒",
                            objects=("orders",), metric="elapsed_s", value=8, ts="10:02")
    ledger = replace(ledger, items=(*ledger.items, measured))
    data["root_cause"].update(title="orders 死元组膨胀", primary_object="orders", db_mechanism="膨胀导致扫描耗时",
                              app_view="报表查询变慢", evidence_ids=["E8"],
                              confirm_check={k: ["E8"] for k in data["root_cause"]["confirm_check"]})
    data["actions"][0].update(kind="清理死元组", target="orders", evidence_ids=["E8"])
    assert validate(ledger, StructuredJudgment.from_dict(data)).ok


def test_gate5_rejects_fabricated_kb_reference_id():
    data = _valid_confirmed_dict()
    data["kb_adoption"] = {"precedent_matched": True, "precedent_id": "S1-20990101-FAKE-99", "precedent_note": "伪造"}
    res = validate(_make_ledger(), StructuredJudgment.from_dict(data), catalog=_make_catalog([]))
    assert any(v.rule == "gate5.fake_kb_ref" for v in res.violations)


# ================================================================ 5. 渲染器、D3 降级、45s 截止与结论包

def test_render_confirmed_outputs_writing_brief_with_measured_numbers_and_hides_trace():
    ledger = _make_ledger()
    judgment = StructuredJudgment.from_dict(_valid_confirmed_dict())
    brief = render_judgment(ledger, judgment)
    assert "写作素材" in brief and "已确证核心根因" in brief
    assert "78.5%" in brief and "pid=1001" in brief and "24 个会话" in brief  # 展开台账实测数字而非仅编号
    assert "需人工执行" in brief and "释放 3 个写锁" in brief
    assert "不要照抄本素材" in brief and "逐项标签" in brief
    assert "看排查过程" in brief
    body, excluded = brief.split("### 正文禁提", 1)
    assert "磁盘 IO 瓶颈" not in body and "磁盘 IO 瓶颈" in excluded
    assert "IO 等待占比不足 2%" not in brief  # 排查过程详情仍只在回放时展开


def test_render_db_normal_writing_brief_contains_metrics_and_guidance():
    judgment = StructuredJudgment.from_dict({
        "status": "db_normal",
        "db_normal": {
            "summary": "数据库 CPU 与 DB_TIME 均处于日常基线，无阻塞与慢 SQL。",
            "key_metrics": ["DB_TIME=12ms/s", "活跃等待=0"],
            "handoff_direction": "建议排查应用连接池与上游网关超时。",
        },
        "kb_adoption": {"precedent_matched": False, "precedent_note": "无匹配先例"},
    })
    brief = render_judgment(_make_ledger(), judgment)
    assert "数据库侧正常" in brief and "数据库总耗时=12ms/s" in brief and "应用连接池" in brief
    assert "DB_TIME" not in brief


def test_d3_retry_escalation_and_degraded_template():
    bad = StructuredJudgment.from_dict({"status": "confirmed", "kb_adoption": {"precedent_matched": False, "precedent_note": "无"}})
    r0 = validate(_make_ledger(retry_count=0), bad)
    r1 = validate(_make_ledger(retry_count=1), bad)
    r2 = validate(_make_ledger(retry_count=2), bad)
    assert not r0.must_degrade and not r1.must_degrade and r2.must_degrade

    md = render_degraded_inconclusive(_make_ledger(retry_count=2), r2.violations)
    assert "还不能确定根因" in md
    assert "还缺少" in md and "**下一步**" in md
    assert "已确认到这一步" not in md and "实测记录" not in md, "v1.7.3:写成人话,不写流程话"
    assert "可能原因 1" not in md and "P0" not in md


def test_render_deadline_check_by_question_class():
    """v1.6.1:分析类 150 秒截止(上限 180 秒),搜索类 45 秒截止(上限 60 秒)。"""
    from dataclasses import replace
    t0 = 1700000000.0
    led = _make_ledger(started_at=t0)
    assert DEFAULT_RENDER_DEADLINE_S == 150.0
    assert not is_past_render_deadline(led, now=t0 + 149.9, deadline_s=DEFAULT_RENDER_DEADLINE_S)
    assert is_past_render_deadline(led, now=t0 + 150.0, deadline_s=DEFAULT_RENDER_DEADLINE_S)
    search = replace(led, query_text="数据库版本是多少")
    assert not is_past_render_deadline(search, now=t0 + 44.9, deadline_s=DEFAULT_RENDER_DEADLINE_S)
    assert is_past_render_deadline(search, now=t0 + 45.0, deadline_s=DEFAULT_RENDER_DEADLINE_S)


def test_conclusion_pack_save_and_zero_db_trace(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    ledger = _make_ledger()
    judgment = StructuredJudgment.from_dict(_valid_confirmed_dict())
    md = render_judgment(ledger, judgment)
    pack = build_pack(ledger, md, judgment=judgment)
    p = save_pack(pack)
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    latest = load_latest("inst1__appdb")
    assert latest is not None and latest.pack_id == pack.pack_id
    trace_md = render_trace(latest)
    assert "磁盘 IO 瓶颈" in trace_md and "pid=1001" in trace_md


