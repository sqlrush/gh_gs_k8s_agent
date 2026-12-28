"""render 的写作回执与整份输出上限(v1.7.8,common/evidence/writing_receipt.py)。

现场(NR-01 一类):写作素材约 30 KB,回执 GSDB_RENDER_WRITING 又把素材抄了一遍(约 23 KB),标准输出约 53 KB,超过
opencode 单次工具输出上限被截断;插件对不上素材,本轮不算收口,正文写成「当前还不能确定根因」。素材里没有等待方
逐条说明可让,最大的「旧案原文（保留供查证）」7.9 KB 也没让出去。

现在:回执每段只给开头、字节数与哈希;整份输出(素材 + 回执)仍按 STDOUT_BUDGET_BYTES,超了先去掉旧案原文,再把计划
全文的条件明细行去掉、只留计划节点;素材末尾再写一次结论状态,回包被截掉开头时也看得到。
"""
from __future__ import annotations

import io
import json
import sys

import pytest

from common.evidence import reading_scope, renderer, save_ledger, writing_receipt
from common.triage import waiter_digest
from test_wp5_memory_diagnose_cli_units import _load_diagnose_module, _make_ledger, _valid_confirmed_dict

BUDGET = waiter_digest.STDOUT_BUDGET_BYTES
ARCHIVE_HEAD = "### 旧案原文（保留供查证）"
ACTION = {"kind": "应用侧处理", "root_cause_id": "RC1", "target": "pid=1001", "executor": "应用侧",
          "approval": "不需要", "text": "回收持锁连接", "evidence_ids": ["E2"]}


def _archive(kib):
    """旧案原文:每行一个字段,共约 kib KB。"""
    row = "- 旧案现场（KB-C-0012）：" + "订单库夜间批处理与在线支付回调争用同一批热点行，" * 6
    return [row] * max(1, kib * 1024 // len(row.encode("utf-8")))


def _plan(nodes):
    """计划全文:每个节点一行(带 cost=),下面跟条件明细;一条明细的句号后接着写台账说明。"""
    lines = ["- [E3] 计划全文："]
    for i in range(nodes):
        lines.append("  ->  Nested Loop  (cost=0.00..%d.00 rows=%d width=64)" % (1000 + i, 10 + i))
        lines.append("        Join Filter: ((o.order_id = d.order_id) AND (o.status = 'PAID'::text) AND (d.amount > 100))")
        lines.append("        Filter: ((o.cust_no = $1) AND (o.order_time >= $2))")
    lines.append("        Index Cond: (d.order_id = o.order_id)。已核对索引目录：orders_cust_idx 存在")
    return "\n".join(lines)


class _Scope:
    """reading_scope 照旧,只在素材里多出一段计划全文(模拟计划读数进素材)。"""

    def __init__(self, plan):
        self.plan = plan

    def section(self, *_args):
        return [self.plan] if self.plan else []

    def __getattr__(self, name):
        return getattr(reading_scope, name)


def _render(tmp_path, monkeypatch, capsys, *, archive_kib=0, plan_nodes=0, judgment=None):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_RENDER_CALL", "budget-call")
    archive = _archive(archive_kib) if archive_kib else []
    monkeypatch.setattr(renderer, "_case_comparison", lambda *_a: ([], list(archive)))
    monkeypatch.setattr(renderer, "reading_scope", _Scope(_plan(plan_nodes) if plan_nodes else ""))
    path = save_ledger(_make_ledger())
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(judgment or _valid_confirmed_dict(actions=[ACTION]))))
    assert _load_diagnose_module().main(["render", "--ledger", str(path), "--judgment=-"]) == 0
    out = capsys.readouterr().out
    body, marker, payload = out.partition("GSDB_RENDER_WRITING ")
    assert marker and "证据门校验通过" in body
    return out, body, json.loads(payload)


def _size(text):
    return len(text.encode("utf-8"))


def test_the_receipt_carries_digests_not_a_second_copy_of_the_material(tmp_path, monkeypatch, capsys):
    out, body, receipt = _render(tmp_path, monkeypatch, capsys, plan_nodes=40)
    assert "sections" not in receipt
    sections = writing_receipt.sections_from(body, receipt)
    assert len(sections) == len(receipt["digests"]) >= 2 and "Join Filter" in sections[0]
    receipt_line = out[len(body):]
    assert _size(receipt_line) < _size(sections[0])           # 回执不随素材变大
    assert sections[0] not in receipt_line and "Join Filter" not in receipt_line


def test_a_material_near_the_limit_drops_the_archived_old_case_first(tmp_path, monkeypatch, capsys):
    """NR-01:没有等待方可让,旧案原文 8 KB。素材约 27 KB,去掉旧案原文就够,计划全文一字不动。"""
    out, body, receipt = _render(tmp_path, monkeypatch, capsys, archive_kib=8, plan_nodes=90)
    assert _size(out) <= BUDGET and out.count("\n") < 2000
    assert ARCHIVE_HEAD not in body
    sections = writing_receipt.sections_from(body, receipt)
    assert sections and sections[0].count("Join Filter") == 90 and sections[0].count("Nested Loop") == 90


def test_still_over_the_limit_the_plan_keeps_only_its_nodes(tmp_path, monkeypatch, capsys):
    out, body, receipt = _render(tmp_path, monkeypatch, capsys, archive_kib=8, plan_nodes=260)
    assert _size(out) <= BUDGET and out.count("\n") < 2000
    assert ARCHIVE_HEAD not in body
    facts = writing_receipt.sections_from(body, receipt)[0]
    assert facts.count("Nested Loop") == 260 and "Join Filter" not in facts and "Filter:" not in facts
    assert "  ->  Nested Loop  (cost=0.00..1259.00 rows=269 width=64)。已核对索引目录：orders_cust_idx 存在" in facts
    assert "回收持锁连接" in facts and "pid=1001" in facts      # 根因与处置不截


def test_within_the_limit_the_archived_old_case_and_the_plan_stay(tmp_path, monkeypatch, capsys):
    out, body, receipt = _render(tmp_path, monkeypatch, capsys, archive_kib=2, plan_nodes=10)
    assert _size(out) <= BUDGET
    assert ARCHIVE_HEAD in body and body.count("旧案现场（KB-C-0012）") == len(_archive(2))
    facts = writing_receipt.sections_from(body, receipt)[0]
    assert facts.count("Join Filter") == 10
    assert ARCHIVE_HEAD not in "\n".join(writing_receipt.sections_from(body, receipt))   # 旧案原文只留查,不进写作


@pytest.mark.parametrize("status,label", [("confirmed", "根因已确证（共 1 个）"), ("potential", "潜在根因（共 1 个，尚未确证）")])
def test_the_material_ends_with_the_conclusion_status_again(tmp_path, monkeypatch, capsys, status, label):
    """结论状态在素材开头写过一次;回包过长被截掉开头时,末尾这一行还在(只在回包里,不进写作素材)。"""
    judgment = _valid_confirmed_dict(actions=[ACTION], status=status)
    _out, body, receipt = _render(tmp_path, monkeypatch, capsys, judgment=judgment)
    assert body.rstrip("\n").split("\n")[-1] == "结论状态：" + label
    assert body.count(label) >= 2
    material = "\n".join(writing_receipt.sections_from(body, receipt))
    assert material and body.count("结论状态：" + label) == material.count("结论状态：" + label) + 1


def test_the_receipt_reader_matches_the_old_and_the_new_format():
    sections = ["【证据门校验通过｜写作素材】\n- 根会话持锁。", "### 写作要求\n- 先写结论。"]
    output = sections[0] + "\n\n### 正文禁提\n- 无\n\n" + sections[1] + "\n"
    new = writing_receipt.receipt_fields(sections, {}, "后备")
    assert writing_receipt.sections_from(output, new) == sections
    assert writing_receipt.sections_from(output, {"sections": sections}) == sections
    assert writing_receipt.sections_from(output.replace("先写结论", "先写处置"), new) == []


def test_plan_outline_leaves_text_without_plan_nodes_alone():
    text = "- [E5] Filter: 这一行不是计划，只是读数说明"
    assert writing_receipt.plan_outline(text) == text
