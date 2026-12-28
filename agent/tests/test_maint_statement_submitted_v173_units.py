"""维护语句的写作提示也看改写前的根因原文;还不能确定根因时授权与维护类可写语句(v1.7.3)。

曾经:根因标题被证据门换成所引读数的摘要后,「序列 / 索引」这类字样跟着没了,MAINT_STATEMENT(写出维护语句、放代码块)
不出,回答只写「把序列推进到……之后」不写语句;还不能确定根因、提交了白名单申请时,素材一律「不写具体语句」。
现在:
  · disposal_rules 同时看证据门改写前的根因原文(标题、机制);原有触发条件不变,有处置时照旧不出;
  · 还不能确定根因的申请规则里,授权、推进序列、启停触发器、重建索引这类可写语句,结束会话、删除、DROP、TRUNCATE、
    REVOKE、调参仍只写方向。
名称都是合成输入。
"""
import time
from types import SimpleNamespace

from common.evidence import playbook, renderer
from common.evidence.corrections import Correction
from common.evidence.ledger import EvidenceItem, EvidenceLedger


def _ledger():
    items = (EvidenceItem("E1", "triage.ddl", "近 24 小时：DDL 3 项", category="change", metric="ddl_count", value=3,
                          objects=("s1.t_doc", "s1.seq_doc_id")),)
    return EvidenceLedger("20300102-100000-abcdefabcdef", "inst__db", "GaussDB 集中式", items=items,
                          started_at=time.time(), query_text="新建单据报主键冲突",
                          eval_window={"begin": "now", "end": "now", "mode": "now"})


def _judgment(actions=()):
    root = SimpleNamespace(title="近 24 小时：DDL 3 项", primary_object="s1.t_doc", db_mechanism="", mechanism="",
                           missing="还差当前值与表内最大号", evidence_ids=("E1",))
    return SimpleNamespace(confirmed_root_causes=lambda: (root,), actions=actions)


_EDITS = (Correction("root_causes[0].title", "迁移后序列 s1.seq_doc_id 没有推进到表内最大号之后", "近 24 小时：DDL 3 项",
                     "所引来源未证实该表述"),
          Correction("actions[0].text", "序列相关的别处原文", "", "处置正文缺少可采用的做法"))


def test_the_rewritten_root_alone_does_not_name_a_maintenance_target():
    assert playbook.MAINT_STATEMENT not in playbook.disposal_rules(_ledger(), _judgment())


def test_the_submitted_root_wording_brings_the_statement_rule_back():
    submitted = renderer._submitted_roots(_EDITS)
    assert submitted == "迁移后序列 s1.seq_doc_id 没有推进到表内最大号之后"     # 只取根因的标题、机制
    assert playbook.MAINT_STATEMENT in playbook.disposal_rules(_ledger(), _judgment(), submitted)


def test_with_actions_the_per_action_hint_still_takes_over():
    act = SimpleNamespace(text="由 DBA 推进序列", target="s1.seq_doc_id", kind="未知", why="", risk_reason="", rollback="")
    assert playbook.MAINT_STATEMENT not in playbook.disposal_rules(_ledger(), _judgment((act,)), "迁移后序列没推进")


def test_without_a_root_the_submitted_wording_alone_does_nothing():
    empty = SimpleNamespace(confirmed_root_causes=lambda: (), actions=())
    assert playbook.MAINT_STATEMENT not in playbook.disposal_rules(_ledger(), empty, "迁移后序列没推进")


def test_inconclusive_proposals_allow_statements_only_for_grants_and_maintenance():
    rule = renderer.INCONCLUSIVE_STATEMENT_RULE      # (rc8)单独成条,给照抄句式
    assert "授权、推进序列、启停触发器、重建索引这类处置照抄「若……，由 DBA 经审批后人工执行：`语句`」" in rule
    assert "对象照申请区块或读数原样写" in rule and "不写「人工补授」这类" in rule
    assert "用户点名的模式、表、账号逐个写进语句、不写成占位" in rule      # (v1.7.8)点名的模式曾写成占位
    assert "结束会话、删除、DROP、TRUNCATE、REVOKE、调参只写方向" in rule
