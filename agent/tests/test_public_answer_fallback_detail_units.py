"""写作服务没出正文时交付的后备正文(public_answer,v1.7.8)。

现场(NR-03 一类):判断过了证据门,写作服务回 HTTP 400,交了后备正文。后备正文的根因段只写标题和锁链读数,
db_mechanism 里的调用方、读数里的过程名和账号全丢了;三条没采用的先例各贴一整段,「因此不能沿用旧案的根因判断」
出现三次。现在:已确证根因补上机理和根因引用的实测读数(截短、有上限、已写过的不重复);没采用的先例每条一句区分,
本次实测和结论句只说一次,整段有总长上限,不上色。读数是手工构造的,应用名、过程名、账号都是编的。
"""
from __future__ import annotations

import re

import pytest

from common.evidence import EvidenceItem, StructuredJudgment, prepare_submission, public_answer
from common.evidence.public_answer import render_public_answer
from test_wp5_memory_diagnose_cli_units import _make_ledger, _valid_confirmed_dict

MECHANISM = ("loan-svc、repay-batch 等调用方在调用 lnx.p_next_bill_no 时争用同一取号行，根会话 pid=1001 持有 "
             "RowExclusiveLock 并停留在 idle in transaction，导致 24 个并发更新排队等待。")
MIX = EvidenceItem(
    id="E6", source="triage.session_mix", kind="measured", category="session_mix", metric="app_sessions", value=54,
    objects=("loan-svc", "repay-batch", "lnd_user"), confirmed=True,
    summary="按应用与语句归并的活跃会话：loan-svc 30 个（CALL lnx.p_next_bill_no('RCPT_LN', $1)，语句号 1949022566）；"
            "repay-batch 24 个（CALL lnx.p_next_bill_no('RCPT_RPY', $1)，语句号 1949022567）")
ACTION = {"kind": "应用侧处理", "root_cause_id": "RC1", "target": "pid=1001", "executor": "应用侧",
          "approval": "不需要", "text": "回收持锁连接", "evidence_ids": ["E2"]}


def _answer(status="confirmed", extra=(MIX,), ids=("E1", "E2", "E6"), mechanism=MECHANISM):
    judgment = _valid_confirmed_dict(actions=[ACTION], status=status)
    judgment["root_cause"].update(evidence_ids=list(ids), db_mechanism=mechanism)
    submission = prepare_submission(_make_ledger(extra_items=tuple(extra)), StructuredJudgment.from_dict(judgment))
    assert submission.result.ok, submission.result.violations
    return render_public_answer(submission)


def test_a_confirmed_root_keeps_its_mechanism_and_the_cited_readings():
    text = _answer()
    assert MECHANISM.rstrip("。") in text
    assert "repay-batch 24 个（CALL lnx.p_next_bill_no('RCPT_RPY', $1)，语句号 1949022567）" in text
    assert "lnd_user" in text, "读数对象里的账号没写进摘要时补在括号里"
    assert "主等待类 锁等待 占比 78.5%" in text
    # 锁链读数已作结论句,不再作为读数重复
    assert text.count("持有 3 个写锁（RowExclusiveLock），阻塞 24 个会话") == 1
    assert "[E" not in text and "E6" not in text


def test_a_potential_root_is_left_as_before():
    text = _answer(status="potential")
    assert MECHANISM.rstrip("。") not in text and "本次实测：" not in text


def test_long_readings_are_cut_at_clause_boundaries_and_capped():
    clause = "批次 %02d 的调用方 repay-batch 在 lnd_user 下等待取号行（等待 %d 秒，语句 CALL lnx.p_next_bill_no($1, $2)）"
    items = tuple(EvidenceItem(id="E%d" % n, source="triage.session_mix", kind="measured", category="session_mix",
                               metric="app_sessions", value=n, objects=("repay-batch",), confirmed=True,
                               summary="；".join(clause % (k, k * n) for k in range(12)))
                  for n in range(6, 14))
    text = _answer(extra=items, ids=("E1", "E2", *(i.id for i in items)))
    readings = text.split("本次实测：", 1)[1].split("\n", 1)[0]
    assert len(readings) <= public_answer.READINGS_CHARS + public_answer.READING_CHARS
    assert readings.count("批次 00 的调用方") <= public_answer.MAX_READINGS
    assert readings.count("（") == readings.count("）"), "不在括号里截断"
    assert re.search(r"批次 \d\d 的调用方 repay-batch 在 lnd_user 下等待取号行（等待 \d+ 秒，语句 [^）]+）。$", readings)


def _comparisons(n, expected="state=active，持锁方是批量作业"):
    return [dict(case_id="S2-202601%02d-LOAN-%02d" % (n % 28 + 1, k), evidence_id="E2", similarity="持锁事务阻塞后续请求",
                 expected=expected + "（第 %d 条）" % k, observed="state=idle in transaction，持锁方是支付回调")
            for k in range(n)]


def _with_cases(monkeypatch, comparisons):
    monkeypatch.setattr(public_answer, "knowledge_guidance",
                        lambda *_a, **_kw: {"comparisons": comparisons, "fallbacks": []})
    return _answer()


def test_each_unadopted_precedent_gets_one_line_and_the_conclusion_is_said_once(monkeypatch):
    text = _with_cases(monkeypatch, _comparisons(3))
    assert text.count("因此不能沿用旧案的根因判断") == 1
    assert text.count("本次实测是 state=idle in transaction，持锁方是支付回调") == 1
    assert text.count("两次都出现了持锁事务阻塞后续请求") == 1
    for case in _comparisons(3):
        assert text.count(case["case_id"]) == 1
        assert "旧案记录的是 " + case["expected"] + "(引用自案例库 " + case["case_id"] + ")" in text
    assert "<font" not in text, "没采用的先例不上色"


def test_the_precedent_paragraph_has_a_total_length_cap(monkeypatch):
    comparisons = _comparisons(12, expected="state=active，" + "持锁方是夜间批量作业，" * 6)
    text = _with_cases(monkeypatch, comparisons)
    paragraph = next(p for p in text.split("\n\n") if "因此不能沿用旧案的根因判断" in p)
    assert len(paragraph) <= public_answer.KNOWLEDGE_CHARS + public_answer.CASE_CHARS + 40
    listed = sum(case["case_id"] in paragraph for case in comparisons)
    assert 0 < listed < len(comparisons)
    assert public_answer.MORE_CASES % (len(comparisons) - listed) in paragraph
    assert paragraph.count("因此不能沿用旧案的根因判断") == 1


def test_the_same_precedent_listed_twice_is_written_once(monkeypatch):
    case, = _comparisons(1)
    text = _with_cases(monkeypatch, [case, dict(case, evidence_id="E1")])
    assert text.count(case["case_id"]) == 1


@pytest.mark.parametrize("colored", [True, False])
def test_format_ref_colours_only_when_asked(colored):
    from common.kb import citestyle
    ref = citestyle.format_ref("S2-20260101", "旧案记录的是 state=active", colored=colored)
    assert ref.endswith("(引用自案例库 S2-20260101)")
    assert ("<font color=" in ref) is colored
