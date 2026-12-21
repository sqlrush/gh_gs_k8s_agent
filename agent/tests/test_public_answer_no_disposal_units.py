"""写作服务没出正文时的后备正文:确证了却没有处置时交代一句(v1.7.2 rc9,evidence/public_answer.NO_DISPOSAL)。

机制:写作那一步两次都失败时交后备正文。确证的根因没有通过的处置、也没有人工止血时,后备正文原先只有环境与根因读数,
读起来像没写完;现在照写作素材的说法补一句「本次没有能落地的处置建议，需要人工判断。」。有处置、有人工止血、
或不是已确证的,不出这一句。样例是手工构造的通用假名字。
"""
from common.evidence.public_answer import NO_DISPOSAL, render_public_answer
from common.evidence.submission import prepare_submission
from test_gate_saturation_units import _db_limit, _db_total, _ledger
from test_triage_idle_manual_fallback_units import _ledger as _lock_ledger, _submit

SATURATED = {"status": "confirmed", "actions": [], "root_causes": [{
    "primary_object": "datname=ledgerdb", "title": "", "db_mechanism": "", "evidence_ids": ["E4", "E3"],
    "confirm_check": {"exists_ids": ["E4"], "time_match_ids": ["E4"], "magnitude_ids": ["E4"],
                      "chain_closed_ids": ["E4", "E3"]}}]}


def _answer(raw):
    checked = prepare_submission(_ledger(_db_limit(), _db_total()), raw)
    assert checked.result.ok, checked.result.violations
    return render_public_answer(checked)


def test_a_confirmed_root_without_any_disposal_says_so():
    answer = _answer(SATURATED)
    assert answer.count(NO_DISPOSAL) == 1
    assert answer.index("datname=ledgerdb") < answer.index(NO_DISPOSAL), "先讲根因读数,再交代处置"


def test_a_potential_root_keeps_its_own_next_step():
    raw = {"status": "potential", "actions": [], "root_causes": [{
        "primary_object": "datname=ledgerdb", "title": "库级连接数到了上限", "evidence_ids": ["E4", "E3"],
        "missing": "缺拒连时段的连接数"}]}
    assert NO_DISPOSAL not in _answer(raw)


def test_a_root_with_a_disposal_or_a_manual_relief_does_not_say_it():
    answer = render_public_answer(_submit(_lock_ledger()))
    assert "**止血（P0）的后备**" in answer and NO_DISPOSAL not in answer
