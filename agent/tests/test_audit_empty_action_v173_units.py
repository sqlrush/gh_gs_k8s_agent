"""素材「以下提交原文未作为写作依据」里不照抄处置的原始 JSON(common/evidence/audit_text.py,v1.7.3 rc9)。

守这几条:
  · 处置用了不认识的字段名、正文为空被舍弃时,素材写一句「一条提交的处置没有正文，未采用」,不出现序列化的字典;
  · 舍弃的处置有正文的,只写正文;原文是普通字符串、或不是处置字段的,照旧原样写。
样例都是虚构的。
"""
import json

from common.evidence import audit_text
from common.evidence.corrections import Correction
from common.evidence.renderer import _audit_lines

EMPTY = json.dumps({"priority": "", "owner": "", "text": "", "evidence_ids": [], "kind": "未知", "step": "人工核对"},
                   ensure_ascii=False)


def test_an_empty_action_is_described_not_dumped():
    lines = _audit_lines([], [Correction("actions[1]", EMPTY, "", "处置动作正文为空")])
    body = "\n".join(lines)
    assert "- 一条提交的处置没有正文，未采用（处置动作正文为空）" in lines
    assert "{" not in body and "priority" not in body and "\\\"" not in body


def test_dropped_actions_keep_only_their_text_and_other_originals_stay():
    kept = json.dumps({"text": "由 DBA 在业务低峰重建索引", "owner": "dba"}, ensure_ascii=False)
    assert audit_text.audit_line("actions[0]", kept, "所挂的潜在根因未保留") == '- "由 DBA 在业务低峰重建索引"（所挂的潜在根因未保留）'
    assert audit_text.audit_line("root_causes[0].title", "原文一句", "所引来源未证实该表述") == '- "原文一句"（所引来源未证实该表述）'
    assert audit_text.audit_line("actions[2]", "{不是 JSON", "x") == '- "{不是 JSON"（x）'
    picked = json.dumps({"candidate_id": "A-E9-APP", "root_cause_id": "RC1"})
    assert audit_text.audit_line("actions[0]", picked, "候选处置的直接证据与所选根因不符") == (
        "- 一条提交的处置没有正文，未采用（候选 A-E9-APP；候选处置的直接证据与所选根因不符）")
