"""证据门退回提示:有缺口时先给下一步、再给改交潜在根因的条件句(v1.7.2 rc9,diagnose.py _return_judgment / _potential_hint)。

守这几条:
  · 台账还差一条才能确证、退回提示点名了下一步时,下一步排在「改交潜在根因」那句之前;
  · 那句写成条件句(照做后仍取不到才改交),最后一次退回也先让照下一步取数、取到按已确证提交,不先劝降级;
  · 没有缺口时照旧(LAST_RETRY_NOTE / POTENTIAL_HINT);有现成组合时照旧给 LAST_RETRY_PROOF_NOTE。
样例沿用 test_gate_proof_gap_units 的手工台账,对象名、条目号与取值与任何回放场景无关。
"""
from common.evidence.gate import GateViolation

from test_gate_proof_gap_units import _cli, _ledger, _limit, _overview, _parts, _render

STEP = "用条目 #6345，本地再加工按该对象求合计"


def _gap_ledger(retry_count=0):
    return _ledger(_limit(), _overview(), *_parts(), retry_count=retry_count)


def test_the_last_retry_gives_the_step_before_the_conditional_potential_note(tmp_path, monkeypatch, capsys):
    cli = _cli()
    err = _render(tmp_path, monkeypatch, capsys, _gap_ledger(retry_count=1))
    assert "还剩 1 次修正机会" in err
    assert STEP in err and cli.LAST_RETRY_GAP_NOTE in err
    assert err.index(STEP) < err.index(cli.LAST_RETRY_GAP_NOTE), "下一步要排在改交潜在根因那句之前"
    assert cli.LAST_RETRY_NOTE not in err and cli.POTENTIAL_HINT not in err


def test_the_potential_sentence_is_conditional_on_the_step_failing():
    cli = _cli()
    note = cli.LAST_RETRY_GAP_NOTE
    assert note.index("先照上面的下一步") < note.index("取到后按已确证提交") < note.index("只有照做后仍取不到") \
        < note.index("才改交 status=potential")
    assert cli.GAP_POTENTIAL_HINT.startswith("照上面的下一步仍取不到") and "才改交 status=potential" in cli.GAP_POTENTIAL_HINT


def test_an_earlier_retry_also_puts_the_step_first(tmp_path, monkeypatch, capsys):
    cli = _cli()
    err = _render(tmp_path, monkeypatch, capsys, _gap_ledger())
    assert STEP in err and cli.POTENTIAL_HINT not in err and cli.LAST_RETRY_GAP_NOTE not in err
    if cli.GAP_POTENTIAL_HINT in err:
        assert err.index(STEP) < err.index(cli.GAP_POTENTIAL_HINT)


def test_the_note_only_changes_when_there_is_a_gap():
    cli = _cli()
    plain = _ledger(_limit())
    gate2 = [GateViolation("root_causes[0]", "gate2.unsupported", "示例")]
    assert cli._potential_hint(plain, gate2, 1, gap=True) == [cli.LAST_RETRY_GAP_NOTE]
    assert cli._potential_hint(plain, gate2, 1) == [cli.LAST_RETRY_NOTE]
    assert cli._potential_hint(plain, gate2, 1, proven=True, gap=True) == [cli.LAST_RETRY_PROOF_NOTE]
    assert cli._potential_hint(plain, gate2, 2, gap=True) == [cli.GAP_POTENTIAL_HINT]
    assert cli._potential_hint(plain, gate2, 2) == [cli.POTENTIAL_HINT]
    assert cli._potential_hint(plain, [], 2, gap=True) == []
