"""风险里「访问该模式下的已授权只读表」不算审批声明(v1.7.7 第 15 轮,B 组发现,action_policy._GRANT_CLAIM)。

B 组 R3 起字符串 risk 读作 risk_reason。H-WLC-04-gold vPCA9pm 末次 render 的第一条处置,风险原文
「……需确认业务确实允许 rpt_user 访问该模式下的已授权只读表。」里的「已授权」命中 _GRANT_CLAIM,
审批写的是「经数据库权限变更审批后由人工执行」(待审批),于是硬退回 gate3.action_approval
「审批文字与本项处置的审批状态或授权对象矛盾」。这里说的是表已有权限,不是声称审批已通过。
现在「已授权」后面紧跟表、对象、只读、权限这类名词时不算审批声明;「已审批」「审批已通过」「已获授权执行」仍算。
夹具(tests/fixtures/v177/d5k2/):vPCA9pm_ledger.json 现场台账原样(只清空时间线与详情文件路径),
vPCA9pm_render.json 是 trajectory.json 里末次 render heredoc 的原文。按 SKILL.md 原样写法(render --session)跑;
现场这次提交另有与审批无关的 gate2.causal_support 退回,修后照旧退回,只是不再多一条审批矛盾。
"""
import io
import json
import pathlib
import time
from dataclasses import replace

import pytest

from common.evidence import action_policy as ap
from common.evidence import submission
from common.evidence.ledger import EvidenceLedger, save_ledger
from common.evidence.schema import ActionItem
from test_evidence_probe_first_units import _diagnose

FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "d5k2"
CONFLICT = "审批文字与本项处置的审批状态或授权对象矛盾"


def _pending(**kw):
    base = {"text": "GRANT USAGE ON SCHEMA acct TO rpt_user;", "priority": "P0", "owner": "dba",
            "approval": "需要且待审批", "evidence_ids": ["E7"]}
    return ActionItem.from_dict({**base, **kw})


def test_render_with_session_takes_the_vpca9pm_grants_without_an_approval_conflict(tmp_path, monkeypatch, capsys):
    data = json.loads((FIX / "vPCA9pm_ledger.json").read_text(encoding="utf-8"))
    ledger = EvidenceLedger.from_dict(data)
    judgment = json.loads((FIX / "vPCA9pm_render.json").read_text(encoding="utf-8"))
    assert "已授权只读表" in judgment["actions"][0]["risk"]
    mod = _diagnose(tmp_path, monkeypatch, ledger.instance_key)
    path = save_ledger(replace(ledger, started_at=time.time() - 5))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(judgment, ensure_ascii=False)))
    code = mod.main(["render", "--session", "g2am54q7qnga", "--ledger", str(path), "--judgment=-"])
    captured = capsys.readouterr()
    out = captured.out + captured.err
    assert code is not None and CONFLICT not in out and "gate3.action_approval" not in out, out[-2500:]
    # 现场这次提交另有 gate2.causal_support 退回(根因引了实例级的 E6、量级与闭环编号不够),与审批无关,照旧退回
    assert "gate2.causal_support" in out, out[-2500:]
    shaped = submission.prepare_submission(ledger, judgment)
    reasons = {c.field: c.reason for c in shaped.corrections}
    assert reasons["actions[0].risk_reason"] == "已按 risk_reason 读取字符串 risk", "走的是 R3 字符串 risk 读入那条路"


@pytest.mark.parametrize("risk", [
    "仅开放 acct 模式访问权限，不新增写权限；需确认业务确实允许 rpt_user 访问该模式下的已授权只读表。",
    "rpt_user 对 t_account 已授权的表级 SELECT 不受影响",
    "只影响已授权对象的访问路径",
    "已授权权限不变，只补模式级 USAGE",
])
def test_already_granted_objects_are_not_an_approval_claim(risk):
    act = _pending(risk_reason=risk)
    assert not ap.approval_conflicts(act), risk
    assert "gate3.action_approval" not in [code for _f, code, _m in ap.field_errors(act)], risk


@pytest.mark.parametrize("text", [
    "该变更已授权，由 DBA 直接执行 GRANT USAGE ON SCHEMA acct TO rpt_user",
    "已获授权执行，由 DBA 执行 GRANT USAGE ON SCHEMA acct TO rpt_user",
    "权限变更已审批，由 DBA 执行 GRANT USAGE ON SCHEMA acct TO rpt_user",
    "审批已通过，由 DBA 执行 GRANT USAGE ON SCHEMA acct TO rpt_user",
    "已经授权给 DBA 执行 GRANT USAGE ON SCHEMA acct TO rpt_user",
])
def test_claims_that_the_change_itself_is_approved_still_conflict_with_a_pending_approval(text):
    assert ap.approval_conflicts(_pending(text=text)), text
