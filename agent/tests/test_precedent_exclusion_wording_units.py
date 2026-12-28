"""先例在写作素材里的写法(v1.7.8,renderer._format_kb_brief / precedent_note / citestyle)。

现场(INS-05 一类):模型交的判断在先例说明里写了「不适用:……与先例不同」,其中一个数字在所引实测里找不到,整段说明被
摘掉;先例于是没了说明,收口时记成「关系尚未核清」,素材里出现「<font color=…>先例题名</font>(引用自案例库 …)……的异同
尚未核实」—— 模型其实已经排除了它,正文却被要求写成没核实,颜色标签还原样漏进巡检正文。

现在:待核先例里模型已写明排除的,写排除理由(只去掉数字对不上的分句,排除结论留下);真没核对的照旧写「异同尚未核实」;
没采用、待核的先例都不上色,只写题名和出处。名称、读数都是合成输入。
"""
from __future__ import annotations

import pytest

from common.evidence import prepare_submission, render_writing_brief
from common.evidence.renderer import EXCLUDED_PRECEDENT_TITLE, UNRESOLVED_PRECEDENT_TITLE
from common.evidence.submission import precedent_waiver
from test_kb_blocking_guidance_units import CASE as LOCK_CASE, sample, submit
from test_kb_precedent_rc5_units import CASE, CHAIN, TITLE, case, with_cases
from test_kb_precedent_rc5_units import judgment as judgment  # noqa: F401  (pytest 夹具)
from test_kb_precedent_rc5_units import ledger as ledger  # noqa: F401

# 模型写在先例说明里的排除理由:结论与读数都对,只有「阻塞链只有 7 层」这个数字在所引实测里找不到
READINGS = "本次 app.orders 更新后事务中空闲的会话 79 个(E1)，近 10 分钟新开 19 个(E2)"
REASON = "不适用：S3-20240102 是三层阻塞链；" + READINGS + "，阻塞链只有 7 层，与先例不同"


def _kb_lines(brief):
    return brief.split("### 知识库依据", 1)[1].split("\n### ", 1)[0] if "### 知识库依据" in brief else ""


def _waived(ledger, judgment, reason):
    if reason:
        judgment["kb_adoption"].update(precedent_note=reason)
    led = with_cases(ledger, case(distinguishing_evidence=CHAIN))
    failed = prepare_submission(led, judgment)
    assert {v.rule for v in failed.result.violations} == {"gate4.precedent_not_adopted"}, failed.result.violations
    closed = precedent_waiver(led, failed)
    assert closed is not None and closed.result.ok and closed.judgment.kb_adoption.unresolved_precedent_ids == (CASE,)
    return render_writing_brief(led, closed)


def test_a_precedent_the_model_excluded_keeps_its_reason_without_the_unverified_number(ledger, judgment):
    brief = _waived(ledger, judgment, REASON)
    kb = _kb_lines(brief)
    line = next(row for row in kb.splitlines() if EXCLUDED_PRECEDENT_TITLE in row)
    assert TITLE in line and CASE in line
    assert READINGS in line and "与先例不同" in line and "不适用" in line
    assert "7 层" not in line, "数字对不上的分句去掉"
    assert UNRESOLVED_PRECEDENT_TITLE not in brief and "异同尚未核实" not in kb
    assert "<font" not in kb, "待核、没采用的先例不上色"


def test_a_precedent_nobody_checked_still_says_so_but_is_not_coloured(ledger, judgment):
    brief = _waived(ledger, judgment, "")
    kb = _kb_lines(brief)
    line = next(row for row in kb.splitlines() if UNRESOLVED_PRECEDENT_TITLE in row)
    assert TITLE + "(引用自案例库 " + CASE + ")" in line
    assert "<font" not in kb and EXCLUDED_PRECEDENT_TITLE not in brief


@pytest.mark.parametrize("reason", [
    "S3-20240102 阻塞链只有 7 层",                                # 没有排除结论
    "本次阻塞链只有 7 层，与先例不同",                              # 排除结论之外全是对不上的数字:去完只剩结论也照用
])
def test_without_an_exclusion_conclusion_the_precedent_stays_unresolved(ledger, judgment, reason):
    brief = _waived(ledger, judgment, reason)
    kb = _kb_lines(brief)
    excluded = EXCLUDED_PRECEDENT_TITLE in kb
    assert excluded == ("不同" in reason)
    assert (UNRESOLVED_PRECEDENT_TITLE in kb) != excluded
    assert "7 层" not in kb


def test_the_unadopted_precedent_comparison_is_not_coloured():
    ledger = sample()
    result = submit(ledger, {"precedent_matched": False, "precedent_id": LOCK_CASE["id"], "precedent_note": "同类阻塞"})
    assert result.result.ok, result.result.violations
    kb = _kb_lines(render_writing_brief(ledger, result))
    line = next(row for row in kb.splitlines() if "需讲清未采用的先例对照" in row)
    assert "出处=" + LOCK_CASE["title"] + "(引用自案例库 " + LOCK_CASE["id"] + ")" in line
    assert "<font" not in line
