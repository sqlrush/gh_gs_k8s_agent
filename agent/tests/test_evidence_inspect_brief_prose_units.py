"""写作素材 · 巡检档的处置要素与潜在根因缺口写成句子,诊断素材原样(common/evidence/brief_prose.py,v1.7.0)。

巡检正文常把素材里的「执行人=应用侧」「审批状态=需要且待审批」「复查要点=…」「还差什么才能确证(提交者):…」原样搬进正文,
读起来像填表。钉住:巡检台账上同一批信息改写成句子(做法、对象、谁来做、需人工执行、审批、复查、风险、依据一样不少),
写作要求里点明不写标签子项、「……人工执行」那句照写;诊断台账的素材一字不变。样例是通用假名字。
(v1.7.3 rc8)人工执行的处置不再单列「执行人=」,执行方与审批并进「实施方式=由……经审批后人工执行」整句。
"""
import pathlib
import sys
from dataclasses import replace

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import test_triage_queued_ddl_units as q  # noqa: E402
from common.evidence import brief_prose, prepare_submission, render_writing_brief  # noqa: E402
from common.evidence.gate import GateResult  # noqa: E402
from common.evidence.submission import Submission  # noqa: E402

FIELDS = ("执行人=", "审批=", "复查要点=", "实施方式=", "动作要点=", "目标对象=", "所据记录=", "还差什么才能确证（提交者）")


def _render(inspect, status="confirmed"):
    """同一份过了诊断证据门的提交,分别按诊断台账、巡检台账渲染(巡检档另有的门槛在别的单测里核对)。"""
    ledger = q._ledger(q._item())
    root = {"candidate_id": "E1", **({"missing": "还差一条库外来源"} if status == "potential" else {})}
    submitted = prepare_submission(ledger, {"status": status, "root_causes": [root], "actions": [
        {"root_cause_id": "RC1", "candidate_id": "A-E1-DDL"}, {"root_cause_id": "RC1", "candidate_id": "A-E1-APP"}]})
    assert submitted.result.ok, submitted.result.violations
    if inspect:
        ledger = replace(ledger, inspect={"session_id": "s", "window": {}, "alert_verdict": "n/a"})
        submitted = Submission(submitted.judgment, GateResult(True), submitted.corrections, ledger, None)
    return render_writing_brief(ledger, submitted)


def test_inspect_material_reads_as_sentences_without_losing_facts():
    for status in ("confirmed", "potential"):
        text = _render(True, status)
        facts = text.split("### 写作要求")[0].split("以下提交原文未作为写作依据")[0]
        assert not [f for f in FIELDS if f in facts], (status, [f for f in FIELDS if f in facts])
        assert "\n  对象=" not in facts and "\n  影响=" not in facts, status
        assert "属于应用侧处理" not in facts, "处置类别不写成「属于……」标签(v1.7.8)"
        for must in ("由 DBA 取消（或由发起方撤回）这条排队中的 DDL", "这一步由 DBA 经审批后人工执行",
                     "这一步由应用方经审批后人工执行",
                     "对象是 会话 8", "做完后，", "依据的实测是 E1", "涉及的对象是 "):
            assert must in facts, (status, must)
        assert brief_prose.NO_LABELS in text and brief_prose.MANUAL_RULE in text
    potential = _render(True, "potential")
    assert "要确证这个原因，提交者交代还差的是还差一条库外来源" in potential
    assert "不拆成「实测依据：」「还差：」" in potential and "缩进的子项" not in potential   # v1.7.2 rc7:骨架本身就要求连贯的话


def test_diagnosis_material_keeps_its_fields_unchanged():
    for status in ("confirmed", "potential"):
        text = _render(False, status)
        assert "动作要点=" in text and "审批=执行前要经审批" in text
        assert "实施方式=由 DBA 经审批后人工执行" in text and brief_prose.NO_LABELS not in text and "\n  对象=" in text
    assert "还差什么才能确证（提交者）：还差一条库外来源" in _render(False, "potential")
    assert "不拆成「实测依据：」「还差：」" in _render(False, "potential")


def test_naturalize_root_object_and_impact():
    assert brief_prose.naturalize(["- 某原因", "  对象=会话 7", "  影响=等锁会话 12 个", "  实测数据：", "  - E1：…"]) == [
        "- 某原因", "  涉及的对象是 会话 7。", "  影响是等锁会话 12 个。", "  实测数据：", "  - E1：…"]


def test_naturalize_merges_one_action_block():
    lines = ["- P1 根治", "  动作要点=核对事务边界\n    · 缩短持锁区间", "  执行人=应用侧", "  审批=不需要审批",
             "  复查要点=复查阻塞链", "  实施方式=需人工执行", "  所据记录=E1、E2", "- 下一条"]
    assert brief_prose.naturalize(lines) == [
        "- P1 根治", "  核对事务边界，缩短持锁区间。", "  这一步需人工执行，由应用侧负责。", "  做完后，复查阻塞链。",
        "  依据的实测是 E1、E2。", "- 下一条"]


def test_naturalize_takes_the_manual_sentence_and_does_not_repeat_the_approval():
    """(v1.7.3 rc8)「实施方式=」是「由 X 经审批后人工执行」整句:原样并进「这一步」那句,不再重复「执行前要经审批」;
    已取得审批这类别的说法照写。"""
    pending = ["- P0 止血", "  动作要点=暂停作业", "  审批=执行前要经审批", "  实施方式=由 DBA 经审批后人工执行"]
    assert brief_prose.naturalize(pending) == ["- P0 止血", "  暂停作业。", "  这一步由 DBA 经审批后人工执行。"]
    granted = ["- P0 止血", "  动作要点=暂停作业", "  审批=已取得这一步的审批", "  实施方式=由 DBA 经审批后人工执行"]
    assert brief_prose.naturalize(granted)[-1] == "  这一步由 DBA 经审批后人工执行，已取得这一步的审批。"
    plain = ["- P1 根治", "  动作要点=缩短事务", "  审批=执行前要经审批", "  实施方式=由应用方人工执行"]
    assert brief_prose.naturalize(plain)[-1] == "  这一步由应用方人工执行，执行前要经审批。"
