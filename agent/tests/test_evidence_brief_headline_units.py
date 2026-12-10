"""写作素材开头与「现象 / 排除项」写法(common/evidence/renderer.py,1.6.1-r2)。

机制:素材开头原写「结论状态：已确证（共 N 个核心根因）」,模型把「已确证」套到用户自述的现象上(如使用率),
写成「这个现象可以确证」。现在已确证时开头写「根因已确证（共 N 个）」;写作要求加一句:用户报告的现象没有本次
实测读数时写成「您反馈的……」,排除项按实测量级写「占比小、不是主要来源」,不写「完全不占」「停了毫无作用」。
其他状态的开头不变;评测侧只认「【证据门校验通过｜写作素材】」前缀。样例是通用假名字。
"""
import json

import pytest

from common.evidence import renderer
from common.evidence.ledger import from_triage_pack
from common.evidence.schema import StructuredJudgment
from common.evidence.submission import prepare_submission
from common.triage import running_sql, summary
from test_triage_r2_disposals_units import STATS_Q, _stats_triage  # noqa: E402

HEAD = "【证据门校验通过｜写作素材】"


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(running_sql, "SAMPLE_INTERVAL_S", 0.0)


def test_confirmed_material_says_the_root_cause_is_confirmed_not_the_phenomenon(tmp_path):
    result = _stats_triage(tmp_path)
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    ledger = from_triage_pack(result, query_text=STATS_Q)
    checked = prepare_submission(ledger, json.loads(out.rstrip("\n").split("\n")[-2]))
    assert checked.result.ok, checked.result.violations
    text = renderer.render_writing_brief(ledger, checked)
    first = text.splitlines()[0]
    assert first.startswith(HEAD + "根因已确证（共 ") and "结论状态：已确证" not in text
    assert "写成「您反馈的……」" in text and "不写「完全不占」「停了毫无作用」" in text


def test_potential_material_keeps_its_status_line_and_gets_the_same_rule(tmp_path):
    result = _stats_triage(tmp_path)
    ledger = from_triage_pack(result, query_text=STATS_Q)
    eid = next(it.id for it in ledger.items if it.kind == "measured" and it.objects)
    judgment = StructuredJudgment.from_dict({"status": "potential", "root_causes": [
        {"title": "示例方向", "primary_object": ledger.by_id()[eid].objects[0], "evidence_ids": [eid],
         "missing": "还缺一项实测"}]})
    lines, _, instructions = renderer._render_confirmed_brief(ledger, judgment)
    assert lines[0].startswith(HEAD + "结论状态：潜在根因（共 1 个")
    assert renderer._REPORTED_AND_EXCLUDED in instructions
