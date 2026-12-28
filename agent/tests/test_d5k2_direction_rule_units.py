"""只写处置方向时,改库、改应用的每一步按类别写齐执行人、审批、风险、回退、复验(v1.7.7 第 15 轮 R4)。

第 14 轮 D5 / K2 调查(r14-findings-d5k2.md S14 / S15,B 形态 22 张,全是 Astra 判的):DIRECTION_RULE 只要求「每一步
都写回退」,DISPOSAL_RULE 只要「谁 + 做什么 + 代价」,潜在根因下还没有处置时那句只要「谁来做、做什么、代价」;
连接池、应用改造、参数这几类最常缺风险与复验(WL-10 BQtBS63 / usFT54G 连接池缺风险,WL-03-L0 与 NR-06 gRfQVKh
应用改造缺风险,WLG-03 gCW44YE 补数缺审批),多出来的防复发项也是生产变更、又缺五要素。
现在:方向规则按类别各给半句(连接池、应用、参数、作业、建索引、重建索引、触发器、序列、补数、统计信息);
改库、改应用的防再发也写回退和复验(常驻要求不净增,靠收紧原句让位);还没有处置的那句补「回退、复验」。
按 SKILL.md 的原样写法(render 带 --session)验证写作要求里带上这一条。
"""
import re

from common import guc_policy
from common.evidence import action_defaults as ad
from common.evidence import renderer
from test_action_tier_units import COUNTS, POTENTIAL, _cli, _render_with_session

FIVE = ("执行人", "审批", "风险", "回退", "复验")
HALVES = {   # 类别 → 半句里要有的词
    "连接池": ("排队或超时", "改回原来的池大小", "复测新连接和报错"),
    "应用": ("上线后对比结果集和耗时", "回滚到上一版本"),
    "参数": ("记下原值", "改后复测同一语句", "改回原值"),
    "作业": ("何时、由谁恢复调度",),
    "重建索引": ("失败时清理无效索引",),
}


def test_direction_rule_asks_for_all_five_elements_with_a_half_sentence_per_category():
    rule = ad.direction_rule(False)
    head = rule.split("：", 1)[0]
    assert all(word in head for word in FIVE), head
    for kind, words in HALVES.items():
        for word in words:
            assert word in rule, (kind, word)
    assert not re.search(r"\d|素材|台账|证据门|题号|评测|setval", rule) and guc_policy.violations(rule) == []
    assert "回退方案" not in rule


def test_prevention_that_is_itself_a_change_needs_the_five_elements_too():
    """常驻写作要求不净增(test_evidence_disposal_rules_units 的 1599 字节):只加一句,靠收紧原句的空格与虚词让位。"""
    assert "改库、改应用的防再发也写回退和复验" in renderer.DISPOSAL_RULE
    total = sum(len(r.encode()) for r in (renderer.DISPOSAL_RULE, renderer.GROUNDING_RULE, renderer.WORDING_RULE))
    assert total <= 1599, total


def test_render_with_session_writes_the_direction_rule_and_the_uncovered_line_asks_for_rollback_and_verify(
        tmp_path, monkeypatch, capsys):
    import time
    from dataclasses import replace
    from common.evidence.ledger import EvidenceLedger, save_ledger
    mod = _cli(tmp_path, monkeypatch, "demo")
    ledger = EvidenceLedger("20261216-140500-abcdefabcdef", "demo", "openGauss 5.0.3", items=(COUNTS,),
                            query_text="备库上的报表查询被取消，怎么处理")
    path = save_ledger(replace(ledger, started_at=time.time() - 5))
    out = _render_with_session(mod, monkeypatch, capsys, path, {**POTENTIAL, "actions": []})
    assert "证据门校验通过" in out and ad.DIRECTION_RULE in out
    assert "回答里写处置方向（谁来做、做什么、代价、回退、复验）" in out, out[-2000:]
