"""自拟处置的字段别名(v1.7.7 第 15 轮 R3,common/evidence/action_fields.py,由 submission._shape 调用)。

现场(第 14 轮 D5 / K2):模型自拟处置时把正文写在 action / detail / command 下、优先级写成 tier、风险写成一句话、
执行方与审批写成「DBA / 对象属主（omm）或管理员」「生产 DDL 变更审批」这类自由文本。schema.ActionItem.from_dict 只认
text,risk 必须是对象,owner 不在枚举里就删:整条处置因「处置动作正文为空」不采用,回答落到兜底或方向模式,
五要素随之丢失(已判不过 WLC-06-loop dZkFMW3 / sGArYA3、NR-05 3RTt3DP、NR-04 uiMCQG2、WLC-02-loop NhsZxZS;
未判 NR-04 tvH8XZQ、WLC-04-loop RPNLXbM、WLC-06-gold tudoS4y)。
现在:text 为空时依次取 action、detail、command、description、content、step,title 只作兜底;tier 读作 priority;
字符串 risk 读作 risk_reason;自由文本的 owner / approval 归一到枚举,归不了的原文留进 note、整条不删;
每归一一处记一条修正(原文留空,不进「未作为写作依据」一节);新建 dict,不改提交原记录。schema 仍只认原字段。
流程规范类的处置(「规范……流程」「后续……时」)不算生产变更,不补五要素、不要求写语句(NhsZxZS 第二条)。
夹具:fixtures/v177/r15_d5k2/action_records.json(13 个试次 render heredoc 的 actions 原样)、renehkx_second.json。
"""
import copy
import io
import json
import pathlib
import time
from dataclasses import replace

import pytest

from common.evidence import action_fields, action_policy, submission
from common.evidence.ledger import EvidenceLedger, save_ledger
from common.evidence.schema import ActionItem, StructuredJudgment
from test_evidence_probe_first_units import _diagnose

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177"
RECORDS = json.loads((FIXTURES / "r15_d5k2" / "action_records.json").read_text(encoding="utf-8"))
LOST = ("dZkFMW3", "3RTt3DP", "uiMCQG2", "NhsZxZS", "sGArYA3", "tvH8XZQ", "RPNLXbM", "tudoS4y")
CONTROLS = ("dLEh2hm", "yobesJR", "9jZa8iV", "vPCA9pm", "RENEhKX")
BODY = {"dZkFMW3": "action", "3RTt3DP": "detail", "uiMCQG2": "action", "NhsZxZS": "action", "sGArYA3": "detail",
        "tvH8XZQ": "title", "RPNLXbM": "command", "tudoS4y": "action", "dLEh2hm": "title", "yobesJR": "action",
        "9jZa8iV": "detail", "vPCA9pm": "action", "RENEhKX": "detail"}


def _shape(trial):
    raw = {"status": RECORDS[trial]["status"], "actions": RECORDS[trial]["actions"]}
    before = copy.deepcopy(raw)
    changes = []
    data = submission._shape(raw, changes)
    assert raw == before, "提交原记录不能被改"
    return data, changes


@pytest.mark.parametrize("trial", LOST + CONTROLS)
def test_body_written_under_another_field_name_becomes_text(trial):
    data, changes = _shape(trial)
    key = BODY[trial]
    for i, (record, act) in enumerate(zip(RECORDS[trial]["actions"], data["actions"])):
        assert act["text"] == record[key].strip(), (trial, i)
        assert ActionItem.from_dict(act).text, (trial, i)
        reasons = [c.reason for c in changes if c.field == f"actions[{i}].text"]
        assert reasons == ["已按 text 读取 %s 字段" % key], (trial, i, reasons)
        assert all(c.original == "" for c in changes if c.field.startswith(f"actions[{i}]")), "归一的修正不进禁提一节"


def test_title_is_only_the_fallback_when_a_body_field_exists():
    data, _ = _shape("dZkFMW3")
    record = RECORDS["dZkFMW3"]["actions"][0]
    assert data["actions"][0]["text"] == record["action"] and data["actions"][0]["text"] != record["title"]


def test_tier_is_read_as_priority_for_nhszxzs():
    data, changes = _shape("NhsZxZS")
    assert [ActionItem.from_dict(a).priority for a in data["actions"]] == ["P0", "P1"]
    assert {c.reason for c in changes if c.field.endswith(".priority")} == {"已按 priority 读取 tier 字段"}


@pytest.mark.parametrize("trial", ("dZkFMW3", "3RTt3DP", "uiMCQG2", "NhsZxZS", "tvH8XZQ", "RPNLXbM", "tudoS4y"))
def test_string_risk_is_read_as_risk_reason(trial):
    data, _ = _shape(trial)
    for record, act in zip(RECORDS[trial]["actions"], data["actions"]):
        item = ActionItem.from_dict(act)
        assert item.risk_reason == record["risk"].strip() and item.risk is None


@pytest.mark.parametrize("raw, owner", [
    ("DBA", "dba"), ("DBA / 对象属主（omm）或管理员", "dba"), ("DBA（会同数据同步/下游负责人）", "dba"),
    ("DBA / 运维团队", "dba"), ("运维/DBA", "dba"), ("掌上银行消息中心应用研发团队", "app"), ("掌上银行应用开发", "app"),
    ("应用开发 / DBA", "both"), ("运维", "ops"), ("ops", "ops"), ("app", "app"),
])
def test_free_text_owner_is_normalized(raw, owner):
    act, _notes = action_fields.normalize({"text": "做法", "owner": raw}, "actions[0]")
    assert ActionItem.from_dict(act).owner == owner


@pytest.mark.parametrize("raw, approval", [
    ("生产 DDL 变更审批", "需要且待审批"), ("需变更审批", "需要且待审批"), ("需走权限变更审批后人工执行", "需要且待审批"),
    ("按生产变更审批流程执行", "需要且待审批"), ("应用代码评审及生产发版审批", "需要且待审批"), ("变更审批 / 发布评审", "需要且待审批"),
    ("无需审批", "不需要"), ("已取得变更审批", "需要且已取得"), ("审批已驳回", "已被驳回"), ("需要且待审批", "需要且待审批"),
])
def test_free_text_approval_is_normalized(raw, approval):
    act, _notes = action_fields.normalize({"text": "做法", "approval": raw}, "actions[0]")
    assert ActionItem.from_dict(act).approval == approval


def test_owner_and_approval_that_cannot_be_normalized_go_to_note_and_the_action_stays():
    record = {"title": "导入白名单条目", "owner": "GRMP 团队", "approval": "看情况", "note": "先联系平台"}
    raw = {"status": "confirmed", "actions": [record]}
    changes = []
    data = submission._shape(raw, changes)
    act = data["actions"][0]
    assert act["text"] == "导入白名单条目" and "owner" not in act and "approval" not in act
    assert act["note"] == "先联系平台；执行方原文：GRMP 团队；审批原文：看情况"
    assert ActionItem.from_dict(act).text == "导入白名单条目"
    assert record == {"title": "导入白名单条目", "owner": "GRMP 团队", "approval": "看情况", "note": "先联系平台"}
    assert not [c for c in changes if c.original], "归不了的不当成「未采用的提交原文」"


def test_text_already_given_is_untouched():
    act, notes = action_fields.normalize({"text": "由 DBA 重建索引", "action": "别的", "priority": "P1"}, "actions[0]")
    assert act["text"] == "由 DBA 重建索引" and notes == ()


@pytest.mark.parametrize("trial, index", [("NhsZxZS", 1), ("yobesJR", 1), ("9jZa8iV", 1), ("dLEh2hm", 1)])
def test_process_rule_actions_are_not_production_changes(trial, index):
    """NhsZxZS 第二条「规范分区维护操作流程：后续……删除分区时同步维护全局索引」是流程规范调整,不补五要素。"""
    data, _ = _shape(trial)
    act = ActionItem.from_dict(data["actions"][index])
    assert action_policy.tier(act) != action_policy.TIER_CHANGE, act.text
    assert action_policy.complete(act) is act


@pytest.mark.parametrize("trial, index", [("NhsZxZS", 0), ("yobesJR", 0), ("9jZa8iV", 0), ("tudoS4y", 0), ("3RTt3DP", 0)])
def test_the_change_next_to_a_process_rule_stays_a_production_change(trial, index):
    data, _ = _shape(trial)
    assert action_policy.tier(ActionItem.from_dict(data["actions"][index])) == action_policy.TIER_CHANGE


def test_render_with_session_reads_the_renehkx_disposal_written_under_detail(tmp_path, monkeypatch, capsys):
    """SKILL.md 原样写法:diagnose.py render --session <句柄> --ledger <台账> --judgment=- <<'JSON'(RENEhKX 第二次提交原样)。
    现场过了证据门,处置写在 detail 下,因「处置动作正文为空」整条不采用;现在照 text 读到正文,按正文本身核对
    (这条没挂根因、没引实测编号,仍不采用;只记中性一句、原文不列进「未作为写作依据」,见
    test_submission_unbound_action_r15_units),修正记录写「已按 text 读取 detail 字段」。"""
    data = json.loads((FIXTURES / "r15_wl" / "wlc06_renehkx.json").read_text(encoding="utf-8"))
    ledger = EvidenceLedger.from_dict(data["ledger"])
    judgment = json.loads((FIXTURES / "r15_d5k2" / "renehkx_second.json").read_text(encoding="utf-8"))["judgment"]
    detail = judgment["actions"][0]["detail"]
    mod = _diagnose(tmp_path, monkeypatch, ledger.instance_key)
    path = save_ledger(replace(ledger, started_at=time.time() - 5))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(judgment, ensure_ascii=False)))
    code = mod.main(["render", "--session", "zjxx7wsmbtyr", "--ledger", str(path), "--judgment=-"])
    out = capsys.readouterr().out
    assert code == 0 and "证据门校验通过" in out, out[-1500:]
    assert "处置动作正文为空" not in out and json.dumps(detail, ensure_ascii=False) not in out, out[-2500:]
    shaped = submission.prepare_submission(ledger, judgment)
    reasons = {c.field: c.reason for c in shaped.corrections}
    assert reasons["actions[0].text"] == "已按 text 读取 detail 字段"
    assert reasons["actions[0].risk_reason"] == "已按 risk_reason 读取字符串 risk"
    assert reasons["actions[0].approval"] == "已按 approval=需要且待审批 读取审批原文"
    assert reasons["actions[0]"] == submission.UNBOUND_ACTION


def test_rc_id_is_read_as_root_cause_id_for_yobesjr():
    data, changes = _shape("yobesJR")
    assert [ActionItem.from_dict(a).root_cause_id for a in data["actions"]] == ["RC1", "RC1"]
    assert {c.reason for c in changes if c.field.endswith(".root_cause_id")} == {"已按 root_cause_id 读取 rc_id 字段"}


@pytest.mark.parametrize("text", [
    "后续由 DBA 在维护窗口重建 acct.ux_trade_no，重建后复查索引状态。",
    "按变更流程由 DBA 在低峰窗口重建索引 acct.ux_trade_no。",
    "纳入变更流程后由 DBA 推进序列 acct.seq_voucher_id。",
])
def test_changes_that_merely_mention_a_process_stay_production_changes(text):
    assert action_policy.tier(ActionItem.from_dict({"text": text, "priority": "P1"})) == action_policy.TIER_CHANGE


def test_structured_judgment_still_reads_only_text():
    """schema 保持严格:不经 _shape 直接 from_dict 时 action 字段不当正文。"""
    j = StructuredJudgment.from_dict({"status": "confirmed", "actions": [RECORDS["tudoS4y"]["actions"][0]]})
    assert j.actions[0].text == ""


def test_skill_md_and_hints_name_the_self_written_action_fields():
    """SKILL.md、巡检判断说明写清自拟处置的字段名,与 ActionItem 认的字段一致。首诊摘要的无候选提示不加:
    摘要有字节上限(MAX_SUMMARY_BYTES),加 30 字节就让临界的摘要(test_triage_must_check_wiring_units 的 XID 题)
    在耗时字段变长时挤掉补查命令。"""
    from common.inspect import judgment_help
    from common.triage import summary
    skill = (pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/SKILL.md").read_text(encoding="utf-8")
    assert "也可沿用旧字段提交自拟处置" not in skill
    known = set(ActionItem.__dataclass_fields__)
    for body in (skill, judgment_help.HELP):
        for field in ("text", "root_cause_id", "priority", "owner", "risk_reason", "rollback", "verify"):
            assert field in body and field in known, field
    assert "自拟处置" not in summary.NO_CANDIDATE_HINT
