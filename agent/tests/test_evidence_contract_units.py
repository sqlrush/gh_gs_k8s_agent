"""用同一批台账同时检查误放行和误退回。名称、指标和时间都是本文件的合成输入。"""
import copy
import json
import pathlib
import subprocess
import sys
from dataclasses import replace

import pytest

from common.evidence import EvidenceItem, EvidenceLedger, StructuredJudgment, validate
from common.evidence.renderer import render_degraded_inconclusive, render_writing_brief
from common.kb import catalog, query
from common.triage import pack as triage
from common.triage.summary import build_judgment_template

CASE = "S2-20240517"
RULE = "GS-XACT-017"
CHECKS = ("exists_ids", "time_match_ids", "magnitude_ids", "chain_closed_ids")


@pytest.fixture
def ledger():
    return EvidenceLedger(
        ledger_id="L-test", instance_key="test", env_summary="测试主库",
        eval_window={"begin": "09:10", "end": "09:18"},
        items=(
            EvidenceItem("E1", "锁链", "会话 731 持锁阻塞 app.jobs 更新，等待者 7 个",
                         category="lockwait", objects=("pid=731", "app.jobs"), metric="waiters",
                         value=7, baseline=0, contribution_pct=62.7, ts="09:13:27"),
            EvidenceItem("E2", "采样", "该时段有 7 个等待者", category="time_model",
                         metric="waiters", value=7, ts="09:14:13"),
            EvidenceItem("E3", "巡检", "app.archive 有死元组", objects=("app.archive",),
                         category="table_bloat", metric="dead_tuples", value=38, contribution_pct=0),
            EvidenceItem("E4", "状态", "会话 731 的 state=active，正在执行", category="session",
                         metric="state", value="active", objects=("pid=731",)),
        ),
        timeline=({"ts": "09:12:41", "summary": "首次采到写入等待", "evidence_id": "E1"},),
    )


@pytest.fixture
def judgment():
    return {
        "status": "confirmed", "root_causes": [{
            "id": "R-lock", "title": "会话 731 持锁阻塞更新", "primary_object": "pid=731",
            "app_view": "更新在排队", "db_mechanism": "写入等待行锁", "impact": "7 个等待者",
            "evidence_ids": ["E1"], "confirm_check": {
                "exists_ids": ["E1"], "time_match_ids": ["E2"],
                "magnitude_ids": ["E1"], "chain_closed_ids": ["E1"],
            },
        }],
        "kb_adoption": {"precedent_note": "知识库无匹配先例"},
        "actions": [{"root_cause_id": "R-lock", "priority": "P1", "text": "联系应用回收持锁连接",
                     "target": "pid=731", "evidence_ids": ["E1"], "why": "释放写入所需的锁",
                     "verify": "复查等待者数量", "risk_reason": "未提交的更新会回滚", "manual": True}],
    }


def check(ledger, judgment, **kwargs):
    return validate(ledger, StructuredJudgment.from_dict(judgment), **kwargs)


def case_ledger(ledger, **fields):
    case = {"id": CASE, "title": "空闲事务阻塞", "distinguishing_evidence": "根会话 state=idle in transaction",
            "anti_patterns": ["严禁直接在数据库里结束会话"], "score": 0.84, "conclusion": "已确认", **fields}
    return replace(ledger, kb_hits={"precedents": [case]})


def test_supported_single_and_independent_second_cause(ledger, judgment):
    assert check(ledger, judgment).ok
    second = EvidenceItem("E8", "计划对比", "09:16 执行 app.jobs 查询，全表扫描耗时 13 秒",
                          metric="scan_duration", value=13, objects=("app.jobs",), ts="09:16")
    judgment["root_causes"].append({
        "id": "R-scan", "title": "app.jobs 查询全表扫描", "primary_object": "app.jobs",
        "app_view": "查询变慢", "db_mechanism": "查询全表扫描", "impact": "耗时 13 秒",
        "evidence_ids": ["E8"], "confirm_check": {k: ["E8"] for k in CHECKS},
    })
    ledger = replace(ledger, items=ledger.items + (second,))
    assert check(ledger, judgment).ok
    judgment["actions"].append({**judgment["actions"][0], "root_cause_id": "R-scan", "target": "app.jobs",
        "evidence_ids": ["E8"], "text": "复查 app.jobs 查询执行计划", "why": "跟踪扫描耗时",
        "verify": "复查查询耗时", "risk_reason": "复查仅采集查询计划"})
    assert check(ledger, judgment).ok


@pytest.mark.parametrize("location,guess", [
    ("title", "疑似连接池耗尽"), ("impact", "不排除网络抖动"), ("data_interpretation", "大概率是磁盘慢"),
    ("mechanism_notes", "推测事务未提交"), ("evidence_points", "可能是缓存争用"),
    ("why", "候选原因有缓存争用"), ("followup_prompt", "或许是磁盘变慢"),
    ("secondary_cause", "怀疑是统计信息陈旧"), ("inconclusive", "可能是磁盘慢"),
    ("db_normal", "疑似网关排队"),
])
def test_uncertain_cause_in_answer_fields(ledger, judgment, location, guess):
    root = judgment["root_causes"][0]
    if location in ("title", "impact", "evidence_points"):
        root[location] = [guess] if location == "evidence_points" else guess
    elif location == "why":
        judgment["actions"][0]["why"] = guess
    elif location == "secondary_cause":
        judgment[location] = {"title": guess, "evidence_ids": ["E3"]}
    elif location in ("inconclusive", "db_normal"):
        judgment = {"status": location, "kb_adoption": judgment["kb_adoption"], location: (
            {"confirmed_so_far": "已定位等待", "missing_evidence": guess, "next_step": "复查等待"}
            if location == "inconclusive" else {"summary": "数据库正常", "handoff_direction": guess})}
    else:
        judgment[location] = guess
    assert not check(ledger, judgment).ok


@pytest.mark.parametrize("mode", ["零贡献", "借对象", "借量级", "单行重复", "已排除", "无关问题"])
def test_unrelated_or_unsupported_root(ledger, judgment, mode):
    root = judgment["root_causes"][0]
    if mode == "借对象":
        root["primary_object"] = "app.shadow"
    elif mode == "借量级":
        root["confirm_check"]["magnitude_ids"] = ["E3"]
    elif mode == "已排除":
        judgment["investigation_trace"] = {"excluded": [{"hypothesis": root["title"], "evidence_id": "E1"}]}
    else:
        root.update(title="app.archive 存在死元组", primary_object="app.archive",
                    app_view="归档变慢", db_mechanism="表膨胀", impact="死元组累积",
                    evidence_ids=["E3"], confirm_check={k: ["E3"] for k in CHECKS})
        judgment["actions"] = []
        if mode == "单行重复":
            ledger = replace(ledger, items=tuple(replace(i, contribution_pct=None) if i.id == "E3" else i for i in ledger.items))
        if mode == "无关问题":
            rich = replace(ledger.items[2], summary="09:14 扫描 app.archive 死元组导致归档变慢",
                           ts="09:14", contribution_pct=31)
            ledger = EvidenceLedger.from_dict({**ledger.to_dict(), "query_text": "app.jobs 更新为何阻塞",
                                               "items": [rich.to_dict()]})
    assert not check(ledger, judgment).ok


@pytest.mark.parametrize("priority", ["P0", "P1", "P2", "INFO"])
@pytest.mark.parametrize("bad", ["漏根因", "假根因", "假证据", "借证", "错表", "正文换表", "缺理由", "缺验证", "无代价", "自动执行"])
def test_actions_bind_to_measured_root_and_are_complete(ledger, judgment, priority, bad):
    act = judgment["actions"][0]
    act["priority"] = priority
    act.update({
        "漏根因": {"root_cause_id": ""}, "假根因": {"root_cause_id": "R-other"},
        "假证据": {"evidence_ids": ["E999"]}, "借证": {"evidence_ids": ["E3"]},
        "错表": {"target": "app.archive"}, "正文换表": {"text": "清理 app.archive 死元组"},
        "缺理由": {"why": ""}, "缺验证": {"verify": ""}, "无代价": {"risk_reason": "", "risk": {}},
        "自动执行": {"manual": False},
    }[bad])
    assert check(ledger, judgment).ok is (bad == "漏根因")


@pytest.mark.parametrize("bad", ["数字", "时间单位", "解读", "假编号", "假排除依据", "空模板", "类型"])
def test_invented_observations_cannot_become_material(ledger, judgment, bad):
    if bad == "数字":
        judgment["root_causes"][0]["impact"] = "731 个等待者"
    elif bad == "时间单位":
        judgment["root_causes"][0]["impact"] = "阻塞 7 分钟"
    elif bad == "解读":
        judgment["data_interpretation"] = "阻塞累计 289 秒"
    elif bad == "假编号":
        judgment["root_causes"][0]["evidence_points"] = ["证据 E999 表明锁阻塞"]
    elif bad == "假排除依据":
        judgment["investigation_trace"] = {"excluded": [{"hypothesis": "排队", "evidence_id": "E99"}]}
    elif bad == "类型":
        judgment["actions"][0]["manual"] = "false"
    else:
        judgment["actions"][0]["why"] = "<为何选择该做法>"
    assert not check(ledger, judgment).ok


@pytest.mark.parametrize("bad", ["空案例", "规范充当案例", "同名根因", "推断巡检", "知识巡检", "伪反证", "歧义台账"])
def test_reference_boundaries(ledger, judgment, bad):
    if bad in ("空案例", "规范充当案例"):
        ledger = replace(ledger, kb_hits={"rules": [{"id": RULE, "severity": "info"}]})
        judgment["kb_adoption"] = {"precedent_matched": True, "precedent_id": RULE if bad == "规范充当案例" else ""}
    elif bad == "同名根因":
        judgment["root_causes"].append(copy.deepcopy(judgment["root_causes"][0]))
    elif bad == "伪反证":
        judgment["kb_adoption"]["rejected_precedent_evidence_ids"] = ["E999"]
    elif bad == "歧义台账":
        ledger = replace(ledger, items=ledger.items + (ledger.items[0],))
    else:
        ledger = replace(ledger, items=(replace(ledger.items[0], kind="inferred" if bad == "推断巡检" else "kb_fact"),))
        judgment = {"status": "issues_found", "health_issues": [{"title": "写入阻塞", "evidence_ids": ["E1"]}],
                    "kb_adoption": judgment["kb_adoption"]}
    assert not check(ledger, judgment).ok


def test_rule_from_files_reaches_serialized_hits_and_gate(tmp_path, ledger, judgment):
    rules = tmp_path / "rules"
    rules.mkdir()
    (rules / "x.yaml").write_text(f"- id: {RULE}\n  severity: error\n  check: advisory\n  rule: 空闲事务回收连接\n")
    result = query.search_with_env("空闲事务回收连接", query.EnvQueryContext(), kb_dir=tmp_path)
    hits = triage._kb_hits_from_result(result)
    assert hits["rules"] and hits["rules"][0]["id"] == RULE
    assert not check(replace(ledger, kb_hits=hits), judgment).ok
    assert query.result_to_dict(result)["items"][0]["clauses"][0]["severity"] == "error"
    judgment["kb_adoption"]["adopted_rule_ids"] = [RULE]
    assert check(replace(ledger, kb_hits=hits), judgment).ok


def test_catalog_recovers_missing_rule_metadata(ledger, judgment):
    cat = catalog.Catalog((catalog.Entry(id=RULE, type="norm", title="回收连接", summary="", file="",
                                         verification="error"),), ())
    hits = {"rules": [{"id": RULE, "title": "回收连接", "score": 0.7}]}
    judgment["kb_adoption"]["not_adopted_reason"] = "按经验可跳过"
    assert not check(replace(ledger, kb_hits=hits), judgment, catalog=cat).ok


@pytest.mark.parametrize("anti,action,allowed", [
    ("严禁直接在数据库里结束会话", "由 DBA 立即终止会话 731", False),
    ("严禁直接在数据库里结束会话", "不要终止会话，请交给应用回收连接", True),
    ("不要切断会话", "不要盲目操作，但请断开阻塞连接", False),
    ("禁止调大 wal_buffers", "把 wal_buffers 提高", False),
    ("禁止调大 wal_buffers", "切勿调大 wal_buffers", True),
    ("禁止调大 wal_buffers", "观察 wal_buffers 的当前值", True),
    ("禁止调大 wal_buffers", "调低 wal_buffers", True),
])
def test_precedent_anti_patterns_preserve_direction_and_negation(ledger, judgment, anti, action, allowed):
    ledger = case_ledger(ledger, anti_patterns=[anti])
    judgment["kb_adoption"] = {"precedent_matched": True, "precedent_id": CASE}
    judgment["actions"][0]["text"] = action
    result = check(ledger, judgment)
    assert ("gate4.anti_pattern" not in {v.rule for v in result.violations}) == allowed


@pytest.mark.parametrize("eid,reason,allowed", [
    ("E1", "先例不适用", False), ("E3", "此次是归档表死元组", False),
    ("E4", "根会话实测 state=active，与空闲事务不符", True),
])
def test_only_distinguishing_measurement_refutes_specific_precedent(ledger, judgment, eid, reason, allowed):
    ledger = case_ledger(ledger)
    judgment["actions"][0]["text"] = "由 DBA 终止阻塞会话"
    judgment["kb_adoption"].update(not_adopted_reason=reason, rejected_precedent_evidence_ids=[eid])
    assert "gate3.action_approval" in {v.rule for v in check(ledger, judgment).violations}
    judgment["actions"][0].update(kind="结束会话", executor="DBA", approval="需要且已取得")
    assert check(ledger, judgment).ok == allowed


def test_material_separates_timeline_exclusions_and_colors_all_sources(ledger, judgment):
    ledger = case_ledger(ledger)
    ledger.kb_hits["rules"] = [{"id": RULE, "title": "空闲事务连接回收规范"}]
    judgment["kb_adoption"].update(precedent_matched=True, precedent_id=CASE, adopted_rule_ids=[RULE])
    judgment["actions"][0]["kb_ref_id"] = RULE
    judgment["investigation_trace"] = {"excluded": [{"hypothesis": "归档表膨胀", "evidence_id": "E3"}]}
    brief = render_writing_brief(ledger, StructuredJudgment.from_dict(judgment))
    assert all(s in brief for s in ("基线", "62.7%", "09:13:27", "09:12:41", "首次采到写入等待"))
    assert brief.count("<font color=#2f6fdb>") == 3 and brief.count("空闲事务连接回收规范") == 2
    main, excluded = brief.split("禁提", 1)
    assert "app.archive" not in main and "app.archive" in excluded and "归档表膨胀" in excluded


def test_degraded_copy_does_not_echo_rejected_text(ledger, judgment):
    judgment["root_causes"][0]["evidence_ids"] = ["E999"]
    md = render_degraded_inconclusive(ledger, check(ledger, judgment).violations)
    assert "还不能确定根因" in md and "**下一步**" in md
    assert not any(s in md for s in ("E999", "[E1]", "R-lock", "confirm_check", "引用了", "measured"))


def test_empty_pack_does_not_invent_evidence_id(ledger):
    pack = triage.TriagePack("p", "测试", "", {}, 0, 0, triage.tl.ReliabilityInfo(), triage.tmodel.TimeModelSummary())
    template = build_judgment_template(pack)
    assert template["status"] == "inconclusive" and "E1" not in str(template)


def test_approval_id_alone_does_not_authorize_prohibited_action(ledger, judgment):
    ledger = replace(ledger, kb_hits={"rules": [{"id": RULE, "severity": "error",
                     "title": "先由应用回收连接，严禁在数据库侧直接结束会话"}]})
    judgment["kb_adoption"]["adopted_rule_ids"] = [RULE]
    judgment["actions"][0]["text"] = "由 DBA 断开阻塞连接"
    assert not check(ledger, judgment).ok


@pytest.mark.parametrize("mode", ["新会话", "新应用", "裸表", "未声明人工", "先例数字", "次因占比"])
def test_support_cannot_be_borrowed_for_other_facts(ledger, judgment, mode):
    root = judgment["root_causes"][0]
    if mode == "新会话":
        root["primary_object"] = "pid=19 / app.jobs"
    elif mode == "新应用":
        root["app_view"] = "应用 invented-writer 的更新在排队"
    elif mode == "裸表":
        judgment["actions"][0]["text"] = "对 archive 执行 VACUUM"
    elif mode == "未声明人工":
        del judgment["actions"][0]["manual"]
        assert check(ledger, judgment).ok
        assert StructuredJudgment.from_dict(judgment).actions[0].manual is True
        return
    elif mode == "先例数字":
        ledger = case_ledger(ledger, title="先例发现 309 个等待者")
        judgment["kb_adoption"].update(precedent_matched=True, precedent_id=CASE)
        root["impact"] = "现在有 309 个等待者"
    else:
        extra = EvidenceItem("E8", "执行计划", "09:16，app.jobs 查询全表扫描耗时 13 秒",
                             ts="09:16", value=13, metric="duration_s", objects=("app.jobs",), contribution_pct=12)
        ledger = replace(ledger, items=ledger.items + (extra,))
        judgment["secondary_cause"] = {"title": "查询扫描慢", "primary_object": "app.jobs",
              "db_mechanism": "全表扫描", "app_view": "查询变慢", "evidence_ids": ["E8"],
              "confirm_check": {k: ["E8"] for k in CHECKS}, "contribution_pct": 98}
    assert not check(ledger, judgment).ok


def test_refuting_one_case_does_not_waive_another(ledger, judgment):
    ledger = case_ledger(ledger)
    other = {**ledger.kb_hits["precedents"][0], "id": "S2-20240518", "distinguishing_evidence": "业务高峰",
             "title": "高峰期间写入阻塞", "anti_patterns": ["禁止高峰期终止会话"]}
    ledger.kb_hits["precedents"].append(other)
    judgment["actions"][0]["text"] = "由 DBA 立即断开会话"
    judgment["kb_adoption"].update(not_adopted_reason="实测 state=active", rejected_precedent_evidence_ids=["E4"])
    result = check(ledger, judgment)
    assert any(other["id"] in v.message and v.rule == "gate4.anti_pattern" for v in result.violations)


def test_unlinked_timeline_is_kept_out_of_confirmed_material(ledger, judgment):
    unrelated = {"ts": "09:17:53", "summary": "归档维护开始", "objects": ["app.archive"]}
    ledger = replace(ledger, timeline=ledger.timeline + (unrelated,))
    brief = render_writing_brief(ledger, StructuredJudgment.from_dict(judgment))
    allowed, excluded = brief.split("禁提", 1)
    assert "归档维护开始" not in allowed and "09:17:53" in excluded


def test_rounded_percent_needs_basis_and_estimate_word(ledger, judgment):
    judgment["root_causes"][0]["impact"] = "约 63%"
    assert check(ledger, judgment).ok
    judgment["root_causes"][0]["impact"] = "63%"
    assert not check(ledger, judgment).ok


@pytest.mark.parametrize("mode", ["偷换机制", "否定证据", "时间错窗", "混入无关记录", "跨字段", "别名冲突", "伪零量级"])
def test_four_conditions_have_independent_meanings(ledger, judgment, mode):
    root = judgment["root_causes"][0]
    if mode == "偷换机制":
        root.update(title="会话 731 因磁盘空间耗尽阻塞更新", db_mechanism="磁盘空间已耗尽")
    elif mode == "否定证据":
        ledger = replace(ledger, items=(replace(ledger.items[0], summary="会话 731 无锁等待，未阻塞更新，等待者 0 个",
                                                value=0, contribution_pct=None),) + ledger.items[1:])
        root["impact"] = "更新被阻塞"
    elif mode == "时间错窗":
        ledger = replace(ledger, items=tuple(replace(it, ts="18:01") if it.id == "E2" else it for it in ledger.items))
    elif mode == "混入无关记录":
        root["evidence_ids"].append("E3")
    elif mode == "跨字段":
        judgment["mechanism_notes"] = "app.archive 死元组导致了这次更新阻塞"
    elif mode == "别名冲突":
        judgment["root_cause"] = {**root, "title": "推测 IO 忙"}
    else:
        ledger = replace(ledger, items=tuple(replace(it, value=0, summary="采样为 0 个等待者")
                                             if it.id == "E2" else it for it in ledger.items))
        root["confirm_check"]["magnitude_ids"] = ["E2"]
    assert not check(ledger, judgment).ok


def test_precedent_refutation_is_available_to_the_writer(ledger, judgment):
    ledger = case_ledger(ledger)
    judgment["kb_adoption"].update(not_adopted_reason="实测 state=active，与先例不同",
                                   rejected_precedent_evidence_ids=["E4"])
    assert check(ledger, judgment).ok
    brief = render_writing_brief(ledger, StructuredJudgment.from_dict(judgment))
    public, excluded = brief.split("禁提", 1)
    assert "正在执行" in public and "[E4]" not in excluded and CASE in public


def test_rate_baseline_never_describes_wait_percent():
    tm = triage.tmodel.TimeModelSummary(dominant_wait_class="LOCK_EVENT", dominant_pct=67.5,
        db_time_ms=50, current_db_ms_per_s=10, baseline_db_ms_per_s=12)
    items = triage._build_evidence(tm, triage.LockChainSummary(), (), None)
    assert all(i.baseline is None for i in items if i.metric == "dominant_wait_pct")
    assert any(i.value == 10 and i.baseline == 12 and i.metric == "db_ms_per_s" for i in items)


def test_two_applicable_cases_can_both_be_adopted(ledger, judgment):
    ledger = case_ledger(ledger)
    other = {**ledger.kb_hits["precedents"][0], "id": "S2-20240518"}
    ledger.kb_hits["precedents"].append(other)
    judgment["kb_adoption"].update(precedent_matched=True, precedent_id=CASE, adopted_precedent_ids=[other["id"]])
    assert check(ledger, judgment).ok
    brief = render_writing_brief(ledger, StructuredJudgment.from_dict(judgment))
    assert other["id"] in brief and CASE in brief


def test_refuted_case_cannot_also_be_the_adopted_case(ledger, judgment):
    ledger = case_ledger(ledger)
    judgment["actions"][0]["text"] = "终止会话"
    judgment["kb_adoption"].update(precedent_matched=True, precedent_id=CASE, not_adopted_reason="实测 state=active",
                                   rejected_precedent_evidence_ids=["E4"])
    assert not check(ledger, judgment).ok


def test_short_id_resolves_unique_case_but_not_a_partial_rule(ledger, judgment):
    ledger = case_ledger(ledger, id=CASE + "-DEMO-写入阻塞")
    judgment["kb_adoption"].update(precedent_matched=True, precedent_id=CASE)
    assert check(ledger, judgment).ok
    ledger.kb_hits["precedents"].append({**ledger.kb_hits["precedents"][0], "id": CASE + "-DEMO-更新排队"})
    assert not check(ledger, judgment).ok
    cat = catalog.Catalog((catalog.Entry(id=RULE, type="norm", title="事务规范", summary="", file=""),), ())
    judgment["kb_adoption"] = {"precedent_note": "无", "adopted_rule_ids": [RULE[:-1]]}
    assert not check(replace(ledger, kb_hits={}), judgment, catalog=cat).ok


def test_inactive_sections_cannot_assert_fake_health_measurements(ledger, judgment):
    judgment["health_issues"] = [{"title": "归档告警", "evidence_ids": ["E3"]}]
    assert not check(ledger, judgment).ok


def test_index_detects_severity_only_change(tmp_path):
    from common.kb.indexer import rule_docs
    rules = tmp_path / "rules"
    rules.mkdir()
    path = rules / "sample.yaml"
    def load(severity):
        path.write_text(f"- id: {RULE}\n  severity: {severity}\n  check: advisory\n  rule: 回收连接\n")
        return rule_docs(tmp_path)[0][0]
    before, after = load("warn"), load("error")
    assert before.content_hash != after.content_hash


def _add_matrix_scan(case, ledger, judgment, act):
    if case in (2, 3, 6, 9):
        scan = EvidenceItem("E8", "计划采样", "09:16，app.jobs 查询全表扫描耗时 13 秒",
                            ts="09:16", metric="duration_s", value=13, objects=("app.jobs",))
        if case == 3:
            scan = replace(scan, kind="inferred", confirmed=False)
        eid = "E3" if case == 6 else "E8"
        obj = "app.archive" if case == 6 else "app.jobs"
        ledger = replace(ledger, items=ledger.items + (scan,))
        judgment["root_causes"].append({"id": "R2", "title": f"{obj} 扫描慢", "primary_object": obj,
            "impact": "查询变慢", "app_view": "查询等待", "db_mechanism": "全表扫描",
            "evidence_ids": [eid], "confirm_check": {k: [eid] for k in CHECKS}})
        judgment["actions"].append({**act, "root_cause_id": "R2", "evidence_ids": [eid], "target": obj,
            "text": "优化查询", "why": "减少扫描", "verify": "复查耗时", "risk_reason": "需回归验证"})
    return ledger


@pytest.mark.parametrize("case", range(1, 20), ids=lambda n: f"C{n:02}")
def test_report_matrix_through_cli(case, ledger, judgment, tmp_path, monkeypatch):
    """按评审表重建场景，直接提交 JSON 检查退出码，区分合法素材和降级正文。"""
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    root, act, kb = judgment["root_causes"][0], judgment["actions"][0], judgment["kb_adoption"]
    ledger = case_ledger(ledger)
    ledger.kb_hits["rules"] = [{"id": RULE, "title": "回收连接", "severity": "error"}]
    kb.update(precedent_matched=True, precedent_id=CASE, adopted_rule_ids=[RULE])
    ledger = _add_matrix_scan(case, ledger, judgment, act)
    if case == 4:
        root["title"] = "可能是应用未提交事务"
    elif case == 5:
        judgment["data_interpretation"] = "候选原因包括磁盘抖动"
    elif case == 7:
        judgment["observations"] = [{"metric": "归档行数", "value": "38"}]
    elif case == 8:
        act.update(root_cause_id="", target="app.archive")
    elif case == 9:
        act["root_cause_id"] = "RC99"
    elif case == 10:
        act.update(priority="P2", root_cause_id="RC99", evidence_ids=["E999"])
    elif case == 11:
        act.update(priority="P0", why="", verify="", risk_reason="", manual=False)
    elif case == 12:
        root["evidence_ids"] = ["E99"]
    elif case == 13:
        act.update(priority="P0", evidence_ids=["E99"])
    elif case == 14:
        act["kb_ref_id"] = "GS-FAKE-999"
    elif case == 15:
        kb.update(precedent_matched=False, precedent_id="", precedent_note="未采用")
    elif case in (16, 18):
        act["text"] = "由 DBA 立即终止会话 731"
        if case == 18:
            kb.update(not_adopted_reason="此次例外", rejected_precedent_evidence_ids=["E1"])
    elif case == 17:
        kb["adopted_rule_ids"] = []
    elif case == 19:
        judgment = {"status": "inconclusive", "kb_adoption": kb, "inconclusive": {
            "confirmed_so_far": "可能是锁，也可能是磁盘慢", "missing_evidence": "缺少故障日志", "next_step": "请提供日志"}}
    path = tmp_path / "ledger.json"
    path.write_text(json.dumps(ledger.to_dict()))
    script = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"
    result = subprocess.run([sys.executable, str(script), "render", "--ledger", str(path), "--judgment", "-",
                             "--kb", str(tmp_path / "kb")], input=json.dumps(judgment), text=True, capture_output=True)
    assert result.returncode == (0 if case in (1, 2, 7, 8) else 2), result.stderr
    assert ("写作素材" in result.stdout) == (case in (1, 2, 7, 8))
    if case == 8:
        positive = result.stdout.split("### 正文禁提", 1)[0]
        assert "目标对象=app.archive" not in positive
    if case == 7:
        allowed, excluded = result.stdout.split("### 正文禁提", 1)
        assert "归档行数" not in allowed and "归档行数" in excluded
        pack = json.loads((tmp_path / "state/conclusions/test/latest.json").read_text())
        assert not pack["judgment"]["observations"]
        assert any(c["field"] == "observations[0]" and "归档行数" in c["original"] for c in pack["corrections"])


def test_uncommitted_transaction_is_positive_blocking_evidence(ledger, judgment):
    ledger = replace(ledger, items=(replace(ledger.items[0], summary="会话 731 因事务未提交导致写入阻塞"),)
                     + ledger.items[1:])
    assert check(ledger, judgment).ok


def test_unqualified_table_and_session_count_are_not_new_objects(ledger, judgment):
    root = judgment["root_causes"][0]
    root.update(primary_object="jobs", impact="等待会话 7 个")
    judgment["actions"][0]["target"] = "jobs"
    assert check(ledger, judgment).ok


def test_assertion_without_a_hypothesis_is_allowed(ledger, judgment):
    judgment.update(status="inconclusive", root_causes=[], actions=[], inconclusive={
        "confirmed_so_far": "已查到写入排队", "missing_evidence": "缺少当时的日志，无法推测根因",
        "next_step": "请补充日志"})
    assert check(ledger, judgment).ok


@pytest.mark.parametrize("text", ["不能不终止会话", "不要终止会话这个做法已过时，必须终止会话",
                                 "不要盲目断开会话仍需在库侧断开会话"])
def test_only_negated_occurrence_is_protected(ledger, judgment, text):
    ledger = case_ledger(ledger)
    judgment["actions"][0]["text"] = text
    judgment["kb_adoption"].update(precedent_matched=True, precedent_id=CASE)
    assert not check(ledger, judgment).ok


def test_non_lock_cause_with_timed_measured_chain(ledger, judgment):
    ev = EvidenceItem("E10", "提交采样", "09:16 日志盘刷写使 app.queue 提交超时，刷写持续 3 秒",
                      metric="flush_s", value=3, ts="09:16", objects=("app.queue",))
    judgment["root_causes"][0].update(title="日志盘刷写使提交超时", primary_object="app.queue",
        impact="提交超时", app_view="写入请求超时", db_mechanism="提交同步刷写日志", evidence_ids=["E10"],
        confirm_check={k: ["E10"] for k in CHECKS})
    action = {**judgment["actions"][0], "target": "app.queue", "text": "复查 app.queue 提交耗时",
              "evidence_ids": ["E10"], "why": "观察日志刷写耗时", "verify": "复核提交采样"}
    judgment["actions"] = []
    ledger = replace(ledger, items=(ev,))
    assert check(ledger, judgment).ok
    judgment["actions"] = [action]
    assert check(ledger, judgment).ok


@pytest.mark.parametrize("bad", ["行数", "先例说明", "反向状态"])
def test_counts_and_state_are_tied_to_their_meaning(ledger, judgment, bad):
    if bad == "行数":
        judgment["data_interpretation"] = "这次更新了 7 行"
    elif bad == "先例说明":
        judgment["kb_adoption"].update(precedent_matched=True, precedent_id=CASE, precedent_note="先例中有 999 个等待者")
        ledger = case_ledger(ledger)
    else:
        root = judgment["root_causes"][0]
        root.update(title="空闲事务持锁阻塞", db_mechanism="会话 731 已处于 idle in transaction", evidence_ids=["E1", "E4"])
    assert not check(ledger, judgment).ok


@pytest.mark.parametrize("bad", ["会话号当量级", "窗外时间线"])
def test_identifiers_and_past_events_cannot_prove_impact_or_timing(ledger, judgment, bad):
    root = judgment["root_causes"][0]
    if bad == "会话号当量级":
        row = replace(ledger.items[3], metric="root_session", value=731)
        root["confirm_check"]["magnitude_ids"] = ["E4"]
        ledger = replace(ledger, items=(*ledger.items[:3], row))
    else:
        row = replace(ledger.items[1], summary="等待者 7 个", ts="")
        event = {"ts": "05:01", "summary": "上次发现该现象", "evidence_id": "E2"}
        ledger = replace(ledger, items=(ledger.items[0], row, *ledger.items[2:]), timeline=(event,))
    assert not check(ledger, judgment).ok


def test_affirmative_rule_with_negative_outcome_does_not_prohibit_its_action(ledger, judgment):
    rule = {"id": RULE, "severity": "error", "rule": "关闭空闲连接不影响已提交事务"}
    judgment["kb_adoption"]["adopted_rule_ids"] = [RULE]
    judgment["actions"][0]["text"] = "关闭空闲连接"
    ledger = replace(ledger, kb_hits={"rules": [rule]})
    assert "gate3.action_approval" in {v.rule for v in check(ledger, judgment).violations}
    judgment["actions"][0].update(kind="结束会话", executor="DBA", approval="需要且已取得")
    assert check(ledger, judgment).ok


@pytest.mark.parametrize("field", ["why", "verify", "rollback"])
def test_action_details_cannot_switch_to_an_unrelated_object(ledger, judgment, field):
    judgment["actions"][0][field] = "检查 app.archive 的空间"
    assert not check(ledger, judgment).ok


def test_rate_cannot_be_used_as_elapsed_time(ledger, judgment):
    rate = EvidenceItem("E5", "负载采样", "数据库总耗时速率", category="time_model",
                        metric="db_ms_per_s", value=12, baseline=5)
    judgment["root_causes"][0]["evidence_ids"].append("E5")
    ledger = replace(ledger, items=(*ledger.items, rate))
    judgment["data_interpretation"] = "耗时 12 秒"
    assert not check(ledger, judgment).ok
    judgment["data_interpretation"] = "数据库总耗时速率为 12 毫秒/秒"
    assert check(ledger, judgment).ok


@pytest.mark.parametrize("field,claim", [("app_view", "外部 RPC 超时导致写入排队"),
                                         ("db_mechanism", "持有 AccessExclusiveLock 阻塞写入")])
def test_specific_application_and_lock_mechanisms_require_a_measurement(ledger, judgment, field, claim):
    judgment["root_causes"][0][field] = claim
    assert not check(ledger, judgment).ok
    row = replace(ledger.items[0], summary=ledger.items[0].summary + "，实测" + claim)
    assert check(replace(ledger, items=(row, *ledger.items[1:])), judgment).ok


@pytest.mark.parametrize("field,value", [("why", "..."), ("verify", "待补充"), ("risk_reason", "略")])
def test_empty_advice_disguised_as_text(ledger, judgment, field, value):
    judgment["actions"][0][field] = value
    assert not check(ledger, judgment).ok


@pytest.mark.parametrize("advice,allowed", [("请应用归还持锁连接", True), ("观察写入耗时", False),
                                          ("无需回收连接，改为观察写入耗时", False)])
def test_required_operation_is_used_by_the_recommendation(ledger, judgment, advice, allowed):
    rule = {"id": RULE, "severity": "error", "rule": "必须先由应用回收持锁连接"}
    judgment["actions"][0]["text"] = advice
    judgment["kb_adoption"]["adopted_rule_ids"] = [RULE]
    ledger = replace(ledger, kb_hits={"rules": [rule]})
    assert "gate4.rule_not_followed" in {v.rule for v in check(ledger, judgment).violations}
    judgment["actions"][0].update(kind="应用侧处理", executor="应用侧", approval="不需要")
    assert check(ledger, judgment).ok is allowed


def test_statement_runtime_is_not_lock_wait_duration(ledger, judgment):
    measured = replace(ledger.items[0], summary=ledger.items[0].summary + "，等待方语句已运行 8 秒")
    observed = replace(ledger, items=(measured,) + ledger.items[1:])
    judgment["root_causes"][0]["evidence_points"] = ["等锁已持续 8 秒"]
    assert any(v.rule == "gate2.unsupported_number" for v in check(observed, judgment).violations)


def test_blocked_duration_takes_only_the_wait_clock_in_the_cited_record(ledger, judgment):
    recorded = replace(ledger.items[0], summary=ledger.items[0].summary + "，等待方语句已运行 18 秒，锁等待耗时 8 秒")
    sample = replace(ledger, items=(recorded,) + ledger.items[1:])
    for seconds, valid in ((18, False), (8, True)):
        judgment["root_causes"][0]["evidence_points"] = [f"更新已被阻塞约 {seconds} 秒"]
        errs = [v for v in check(sample, judgment).violations if v.rule == "gate2.unsupported_number"]
        assert bool(errs) is not valid


def test_writing_material_names_causes_and_preserves_database_version(ledger, judgment):
    from common.evidence.renderer import render_writing_brief
    model = StructuredJudgment.from_dict(judgment)
    material = render_writing_brief(replace(ledger, env_summary="openGauss 7.0.0-RC3"), model)
    assert "openGauss 7.0.0-RC3" in material
    assert model.confirmed_root_causes()[0].title in material
    assert "[E1]" not in material and "根因 RC1" not in material and "[RC1]" not in material

def test_ordinary_graph_path_is_visible_but_not_a_measured_fact():
    from common.triage.summary import _knowledge_line
    path = query.PathRef("写入等待", "长事务持锁", "高风险操作", (CASE,), ("archive",))
    refs = query.FindingRefs("x", "", "", paths=(path, path))
    result = query.QueryResult(query.KbStatus(True), items=(refs,))
    hits = triage._kb_hits_from_result(result)
    assert not hits["precedents"] and not hits["defects"]
    line = _knowledge_line(hits)
    assert line.count("写入等待") == 1 and "图谱" in line and "长事务持锁" in line
    assert CASE in line and "待核" in line and "高风险操作" not in line
    case = query.Ref("case:" + CASE, "case", "写入", 0.89)
    hits = triage._kb_hits_from_result(replace(result, items=(replace(refs, cases=(case,)),)))
    assert "先例" in _knowledge_line(hits) and "图谱" in _knowledge_line(hits)
    assert len(hits["precedents"]) == 1 and len(hits["graph_paths"]) == 1
