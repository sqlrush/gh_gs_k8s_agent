"""巡检判级:判级表(P0/P1 须有依据:此刻正在发生的急性实测、告警核实属实、或正在恶化的风险;都没有封顶 P2)、
核实结论封顶、健康世界不出 P0/P1、「待人工确认」条目。"""
import dataclasses

import pytest

from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.inspect import attention, severity as sv


def _ledger(*items):
    return EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="e", items=tuple(items),
                          inspect={"session_id": "ses_x"})


def _item(eid, **kw):
    return EvidenceItem(id=eid, source=kw.pop("source", "triage.cpu_rank"), summary="s", **kw)


def _judgment(status, **kw):
    return StructuredJudgment.from_dict({"status": status, **kw})


@pytest.mark.parametrize("claimed,deviates,expected", [
    ("P0", True, "P0"), ("P0", False, "P2"), ("P1", True, "P1"), ("P1", False, "P2"),
    ("P2", True, "P2"), ("P2", False, "P2"), ("INFO", True, "P2"), ("", False, "P2"),
])
def test_level_table(claimed, deviates, expected):
    assert sv.grade(claimed, deviates) == expected


@pytest.mark.parametrize("verdict", sv.SETTLED_VERDICTS)
def test_settled_alert_caps_at_p2(verdict):
    assert sv.grade("P0", True, verdict) == "P2"
    assert sv.grade("P1", True, "confirmed") == "P1"


@pytest.mark.parametrize("severity,deviates,expected", [
    ("CRITICAL", True, "P0"), ("CRITICAL", False, "P2"), ("WARN", True, "P1"), ("NOTICE", True, "none"),
    ("OK", True, "none"),
])
def test_finding_level(severity, deviates, expected):
    assert sv.finding_level(severity, deviates) == expected


def test_item_deviation_rules():
    assert sv.item_deviates(_item("E1", value=150, baseline=100))           # +50%
    assert not sv.item_deviates(_item("E2", value=120, baseline=100))
    assert not sv.item_deviates(_item("E3", value=150, baseline=100, confirmed=False))
    assert not sv.item_deviates(_item("E4", value=150, baseline=100, kind="claimed"))
    assert sv.item_deviates(_item("E5", source="triage.lock_chain"))           # 此刻正在发生的阻塞
    assert sv.item_deviates(_item("E6", source="api:x", category="inspect", metric="time"))
    assert not sv.item_deviates(_item("E7", source="api:x", category="inspect", metric="phenomenon"))
    assert not sv.item_deviates(_item("E8", value="高", baseline="低"))
    assert sv.deviates(("E9",), {}, onset_found=True)


def _issues(severity, evidence):
    return _judgment("issues_found", health_issues=[{"severity": severity, "title": "连接数逼近上限",
                                                     "impact": "i", "action": "a", "evidence_ids": evidence}])


def test_health_issue_without_a_basis_is_capped_at_p2():
    # 单纯偏离同期基线不再算依据(修改说明 2.8):要此刻正在发生、告警属实或正在恶化
    deviating = _ledger(_item("E1", value=95, baseline=40))
    assert sv.overall(_issues("P0", ["E1"]), deviating) == ("issues", "P2")
    acute = _ledger(_item("E1", source="triage.lock_chain"))
    assert sv.overall(_issues("P0", ["E1"]), acute) == ("issues", "P0")
    assert sv.overall(_issues("P0", ["E1"]), deviating, verdict="confirmed") == ("issues", "P0")
    assert sv.overall(_issues("P0", ["E1"]), acute, verdict="recovered") == ("issues", "P2")


def _root(status, priority, evidence, **extra):
    return _judgment(status, root_causes=[{"title": "大事务长时间持锁", "app_view": "a", "db_mechanism": "m",
                                           "evidence_ids": evidence, "id": "RC1", **extra}],
                     actions=[{"priority": priority, "owner": "dba", "text": "t", "root_cause_id": "RC1",
                               "evidence_ids": evidence}])


def test_root_cause_grade_uses_action_priority_and_deviation():
    acute = _ledger(_item("E1", source="triage.lock_chain"))
    graded = sv.graded_items(_root("confirmed", "P0", ["E1"]), acute)
    assert [(g.claimed, g.level, g.deviates) for g in graded] == [("P0", "P0", True)]
    flat = _ledger(_item("E1", value=10, baseline=10))
    assert sv.overall(_root("confirmed", "P0", ["E1"]), flat) == ("issues", "P2")
    assert sv.overall(_root("confirmed", "P0", ["E1"]), flat, onset_found=True) == ("issues", "P2")   # 拐点不算依据
    assert sv.overall(_root("potential", "INFO", ["E1"]), flat) == ("issues", "P2")


@pytest.mark.parametrize("status", ["healthy", "db_normal"])
def test_healthy_world_never_gets_p0_p1(status):
    acute = _ledger(_item("E1", source="triage.lock_chain"))
    assert sv.overall(_judgment(status), acute, onset_found=True) == ("healthy", "none")
    assert sv.graded_items(_judgment(status), acute) == ()


def test_inconclusive_is_p2_issue():
    j = _judgment("inconclusive", inconclusive={"missing_evidence": "锁等待的持有者"})
    assert sv.overall(j, _ledger()) == ("issues", "P2")


def test_top_order():
    assert sv.top(["P2", "P0", "P1"]) == "P0" and sv.top([]) == "none" and sv.top(["x"]) == "none"


def test_attention_items():
    potential = _root("potential", "P1", ["E1"], missing="持锁会话的语句文本")
    got = attention.items(potential, verdict="metric_mismatch", verdict_basis="库内 CPU 只有 30%",
                          unchecked=("api.a", "api.b"),
                          claims=({"slot": "change", "summary": "昨天改了参数"}, {"slot": "time", "summary": "九点半"}),
                          measured_slots=("time",))
    assert got[0] == "要确认是不是「大事务长时间持锁」造成的，还需要：持锁会话的语句文本"
    assert "库内 CPU 只有 30%" in got[1] and "api.a、api.b" in got[2]
    assert got[3] == "触发方说的「昨天改了参数」，这次没有实测能印证，需要再核实" and len(got) == 4
    assert "这次没能查到" in got[2] and "需要有人" in got[1]


def test_attention_bounds_and_state_reader():
    many = tuple("api.%d" % i for i in range(9))
    assert "等 9 项" in attention.items(None, unchecked=many)[0]
    assert attention.items(_judgment("healthy")) == ()
    state = {"alert_verdict": "not_reproduced", "alert_basis": "此刻 CPU 25%", "unchecked": ["onset"],
             "claims": [{"slot": "time", "summary": "九点半"}], "slots": {"time": {"state": "measured"}}}
    got = attention.from_state(None, state)
    assert len(got) == 2 and "没有复现" in got[0] and "拐点定位" in got[1]
    assert attention.label("mgmt") == "管控平台接口（全部）" and attention.label("x.py") == "x.py"


def test_graded_is_immutable():
    g = sv.Graded("t", "P1", "P2", False)
    with pytest.raises(dataclasses.FrozenInstanceError):
        g.level = "P0"


def _health(*issues):
    return _judgment("issues_found", health_issues=[
        {"severity": sev, "title": title, "impact": impact, "action": "a", "evidence_ids": ["E1"], "exemption_code": code}
        for sev, title, impact, code in issues])


def test_health_issues_go_through_script_grading():
    acute = _ledger(_item("E1", source="triage.lock_chain"))
    j = _health(("P0", "连接数逼近上限", "i", "CONN_HIGH"), ("P1", "复制槽不保留 WAL", "单机部署", "WAL_SLOT_INACTIVE"))
    graded = sv.graded_items(j, acute)
    assert [(g.code, g.bucket, g.level) for g in graded] == [("CONN_HIGH", "actionable", "P0"),
                                                             ("WAL_SLOT_INACTIVE", "env_fact", "none")]
    assert sv.overall(j, acute) == ("issues", "P0")


def test_long_standing_finding_is_observation():
    deviating = _ledger(_item("E1", value=95, baseline=40))
    j = _health(("P0", "连接数逼近上限", "i", "CONN_HIGH"))
    graded = sv.graded_items(j, deviating, persistent_codes=("CONN_HIGH",))
    assert (graded[0].bucket, graded[0].level, graded[0].deviates) == ("observation", "P2", False)


def test_only_env_facts_means_healthy():
    j = _health(("P1", "复制槽不保留 WAL", "单机部署", "WAL_SLOT_INACTIVE"))
    assert sv.overall(j, _ledger(_item("E1", source="triage.lock_chain"))) == ("healthy", "none")


def test_finding_code_read_from_cited_item_when_not_written():
    from common.inspect import health_grade
    item = EvidenceItem(id="E1", source="gaussdb-health", summary="连接数 95%（发现 CONN_HIGH，阈值 80；…）")
    issue = _health(("P1", "连接数逼近上限", "i", ""))
    assert health_grade.issue_code(issue.health_issues[0], {"E1": item}) == "CONN_HIGH"


# ---- 修改说明 2.8:P0 / P1 要有依据,都没有封顶 P2 并写明原因 ------------------------------------------------------

def _change_root(priority="P1"):
    return _root("confirmed", priority, ["E3"])


def test_claimed_p1_without_alert_acute_or_worsening_is_capped_with_a_reason():
    # 变更后巡检:语句变慢几倍(偏离同期基线)、没有告警、没有此刻正在发生的影响 —— 申报 P1 封顶 P2
    slow = _ledger(_item("E3", source="triage.sql_delta", value=6519624.1, baseline=1925287.9))
    graded = sv.graded_items(_change_root(), slow)
    assert [(g.claimed, g.level, g.capped, g.basis) for g in graded] == [("P1", "P2", True, "")]
    assert sv.cap_lines(graded) == ("「大事务长时间持锁」报的是 P1，但这次没有告警属实、没有此刻正在发生的影响、"
                                    "也没有在恶化的风险，按需处理，定为 P2",)
    assert sv.overall(_change_root(), slow, onset_found=True) == ("issues", "P2")


def test_acute_alert_or_worsening_keeps_the_claimed_level():
    acute = _ledger(_item("E3", source="triage.lock_chain"))
    assert sv.overall(_change_root("P0"), acute) == ("issues", "P0")
    memory = _ledger(_item("E3", source="triage.running_mem"))
    assert sv.overall(_change_root("P0"), memory) == ("issues", "P0")
    slow = _ledger(_item("E3", source="triage.sql_delta", value=10, baseline=2))
    assert sv.overall(_change_root(), slow, verdict="confirmed") == ("issues", "P1")
    archive = EvidenceItem(id="E3", source="record:gaussdb-health", metric="归档落后量", value="173.8G",
                           summary="此刻归档落后量 = 173.8G（发现 ARCHIVE_LAG，阈值 >10.0G）")
    graded = sv.graded_items(_change_root(), _ledger(archive))
    assert graded[0].level == "P1" and graded[0].basis.startswith("正在恶化") and not graded[0].capped


def test_settled_alerts_and_p2_claims_are_not_reported_as_capped():
    acute = _ledger(_item("E3", source="triage.lock_chain"))
    assert sv.cap_lines(sv.graded_items(_change_root(), acute, verdict="recovered")) == ()
    assert sv.cap_lines(sv.graded_items(_change_root("P2"), _ledger(_item("E3")))) == ()


def _potential(**rc):
    return _judgment("potential", root_causes=[{"id": "RC1", "evidence_ids": ["E1"], "missing": "平台未采到这条语句", **rc}],
                     actions=[])


def test_a_root_whose_title_was_dropped_is_still_named_in_needs_human():
    # 标题被证据门的写作校正摘掉时(数字、说法没出处),待人工确认不能出现「潜在根因「」」
    named = attention.from_state(_potential(title="", primary_object="pid=7001（report-app）"), {})
    assert named[0] == "要确认是不是「pid=7001（report-app）」造成的，还需要：平台未采到这条语句"
    by_cause = attention.from_state(_potential(title="", db_mechanism="哈希连接把动态内存占去大半。语句结束即释放"), {})
    assert by_cause[0] == "要确认是不是「哈希连接把动态内存占去大半」造成的，还需要：平台未采到这条语句"
    bare = attention.from_state(_potential(title=""), {})
    assert bare[0] == "要确认这个原因，还需要：平台未采到这条语句" and "「」" not in bare[0]
    titled = attention.from_state(_potential(title="报表长查询占用大量动态内存", primary_object="pid=7001"), {})
    assert titled[0].startswith("要确认是不是「报表长查询占用大量动态内存」造成的")
    long_title = attention.from_state(_potential(
        title="统计行数（reltuples）300000000 少于实时行数（n_live_tup）329000000，语句 2718406935 换计划变慢",
        primary_object="2718406935"), {})
    assert long_title[0] == "要确认是不是「2718406935」造成的，还需要：平台未采到这条语句"      # 长标题不照抄、不截断
    assert "…" not in long_title[0] and "还差：" not in long_title[0]
    graded = sv.graded_items(_potential(title="", primary_object="pid=7001"), _ledger(_item("E1")))
    assert graded[0].title == "pid=7001"
