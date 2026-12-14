"""证据门 · 参数处置:回退到变更前的值、按应用账号设置、会话级设置不静默丢弃(v1.7.0)。

钉住:
- 回退到变更记录里的旧值(单位换算后相同)是撤销一次变更,豁免 B 类作用域写法;目标值与旧值不同、没引变更记录、
  没写回到哪个值,都明确退回(gate3.guc_rollback);提交原文还要写明人工在平台 / 按变更流程执行与影响面;
- 按应用账号单独设置(ALTER ROLE … SET)算写明了作用域;全局调大照旧拦;
- 会话级设置:根因证据里有该参数(变更记录)时采用;没有时明确退回并说明原因,不再静默丢弃。
样例是通用假名字。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import param_change_fixture as fx  # noqa: E402
from common import guc_policy  # noqa: E402
from common.evidence import renderer  # noqa: E402
from common.evidence.gate import validate  # noqa: E402
from common.evidence.schema import StructuredJudgment  # noqa: E402
from common.evidence.submission import prepare_submission  # noqa: E402

RULE = "gate3.guc_rollback"


def _rules(ledger, data):
    return {v.rule: v.message for v in validate(ledger, StructuredJudgment.from_dict(data)).violations}


def _rollback(text=fx.ROLLBACK, **over):
    return fx.action(text, owner="dba", executor="DBA", risk_reason=fx.ROLLBACK_RISK, **over)


def test_rollback_to_the_recorded_old_value_is_exempt_from_scope_wording():
    ledger = fx.ledger(fx.standard_items())
    data = fx.judgment(actions=[_rollback()])
    rules = _rules(ledger, data)
    assert "gate3.guc_policy" not in rules and RULE not in rules, rules
    result = prepare_submission(ledger, data)
    assert result.result.ok, result.result.violations
    assert [a.text for a in result.judgment.actions] == [fx.ROLLBACK]


def test_rollback_material_states_the_old_value_scope_and_manual_execution():
    ledger = fx.ledger(fx.standard_items())
    result = prepare_submission(ledger, fx.judgment(actions=[_rollback()]))
    text = renderer.render_writing_brief(ledger, result)
    assert "### 参数回退" in text and "撤销变更记录 E1" in text and "65536 kB" in text
    assert "全实例所有会话" in text and "管控平台" in text


def test_rollback_to_another_value_is_rejected_even_with_session_wording():
    ledger = fx.ledger(fx.standard_items())
    data = fx.judgment(actions=[_rollback(fx.ROLLBACK.replace("64MB", "32MB") + "，所有会话生效")])
    rules = _rules(ledger, data)
    assert "回退目标值 32MB 与变更记录里的原值不同" in rules[RULE]
    assert not prepare_submission(ledger, data).result.ok


def test_rollback_equal_in_another_unit_is_the_same_value():
    ledger = fx.ledger(fx.standard_items())
    data = fx.judgment(actions=[_rollback(fx.ROLLBACK.replace("64MB", "65536kB"))])
    assert RULE not in _rules(ledger, data)


def test_rollback_without_a_change_record_or_value_is_rejected():
    ledger = fx.ledger(fx.standard_items())
    plain_root = fx.root(evidence=("E2", "E4"), time_match=("E4",))
    no_record = fx.judgment(plain_root, [_rollback(evidence_ids=["E4"])])
    assert "没有引用记录了原值的变更记录" in _rules(ledger, no_record)[RULE]
    no_value = fx.judgment(actions=[_rollback("由 DBA 按变更流程在管控平台回退这次 work_mem 变更")])
    assert "回退要写明回到的值" in _rules(ledger, no_value)[RULE]


def test_rollback_must_state_platform_or_change_flow_and_impact_when_submitted():
    ledger = fx.ledger(fx.standard_items())
    bare = fx.judgment(actions=[fx.action("把 work_mem 回退到变更前的 64MB", owner="dba", executor="DBA")])
    result = prepare_submission(ledger, bare)
    assert not result.result.ok
    fields = {v.field for v in result.result.violations if v.rule == RULE}
    assert fields == {"actions[0].manual", "actions[0].risk_reason"}


def test_role_level_setting_counts_as_a_scope():
    text = "对应用账号执行 ALTER ROLE app_user SET work_mem = '64MB'"
    assert guc_policy.violations(text) == []
    assert guc_policy.violations("ALTER USER app_user IN DATABASE appdb SET work_mem = '64MB'") == []
    assert [n for n, _s, _w in guc_policy.violations("调大 work_mem 到 64MB")] == ["work_mem"]
    ledger = fx.ledger(fx.standard_items())
    result = prepare_submission(ledger, fx.judgment(actions=[fx.action(text)]))
    assert result.result.ok, result.result.violations
    assert [a.text for a in result.judgment.actions] == [text]


def test_session_level_setting_is_adopted_when_the_root_cites_the_change():
    ledger = fx.ledger(fx.standard_items())
    result = prepare_submission(ledger, fx.judgment(actions=[fx.action(fx.SESSION)]))
    assert result.result.ok, result.result.violations
    assert [a.text for a in result.judgment.actions] == [fx.SESSION]


def test_session_level_setting_without_parameter_evidence_is_rejected_not_dropped():
    ledger = fx.ledger(fx.standard_items())
    plain_root = fx.root(evidence=("E2", "E4"), time_match=("E4",))
    result = prepare_submission(ledger, fx.judgment(plain_root, [fx.action(fx.SESSION, evidence_ids=["E4"])]))
    assert not result.result.ok
    scope = [v.message for v in result.result.violations if v.rule == "gate3.action_scope"]
    assert scope and "work_mem" in scope[0] and "变更记录" in scope[0]


def test_parameter_action_dropped_by_the_material_projection_is_rejected():
    ledger = fx.ledger(fx.standard_items())
    odd = fx.action("由应用在执行语句 1001 的会话里单独设置 work_mem = 64MB，再观察 3 天")
    ok = prepare_submission(ledger, fx.judgment(actions=[odd]))
    assert ok.result.ok and ok.judgment.actions        # 能采用的部分照常采用
    unsupported = fx.action("由应用在执行语句 1001 的会话里单独设置 work_mem = 256MB")
    result = prepare_submission(ledger, fx.judgment(actions=[unsupported]))
    assert not result.result.ok
    assert any(v.rule == "gate3.empty_text" and "调参建议" in v.message for v in result.result.violations)


def test_global_increase_is_still_blocked():
    ledger = fx.ledger(fx.standard_items())
    rules = _rules(ledger, fx.judgment(actions=[fx.action("调大 work_mem 到 64MB", owner="dba", executor="DBA")]))
    assert "gate3.guc_policy" in rules
