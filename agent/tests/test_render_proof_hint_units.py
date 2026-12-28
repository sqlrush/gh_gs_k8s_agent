"""证据门退回提示:台账里有能直接确证的分项读数时给现成组合(v1.7.2 rc7 复盘,gate.breakdown_proof / proof_hint_lines / excerpt_items,diagnose.py _return_judgment)。

守这几条:
  · 有统计区间覆盖故障时期的分项读数(grounding.breakdown_proof)时,退回提示写出 primary_object、evidence_ids 与确证四条件
    的编号(时间吻合引统计重置那条记录),不再提示改交潜在根因;只剩一次机会时写明最后一次,但改说照组合按已确证提交
    (v1.7.2 rc9:原先这时照旧劝改交潜在根因);
  · 台账原文摘录先列这个组合用到的记录、再列白名单读数、最后其余实测,关键读数不再被字数上限截掉;
  · 没有这种读数(只有合计冲突数、旧账大头而近期少数不少等)时退回提示与之前一致,照旧提示可改交潜在根因;
  · 提示里的组合按证据门核对过:照抄提交能过。
"""
import importlib.util
import io
import json
import pathlib
import time
import types
from dataclasses import replace

from common.evidence import gate, grounding, readings, save_ledger
from common.evidence.gate import GateViolation
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment

_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"
WL = "record:gaussdb-whitelist run"
ENTRY = "白名单条目 #8021 冲突计数"
AT = "2026-12-16 14:05:00"
RESET = "2026-12-07 06:53:00"
DB = "datname=orders"
ROW = "datname=orders，confl_snapshot=412，confl_lock=3，confl_bufferpin=0，confl_deadlock=0"
TOTAL = "datname=orders，numbackends=12，xact_commit=88000，xact_rollback=40，conflicts=415，deadlocks=0，temp_files=0"
QUERY = "这几天备库上的报表查询老是被取消，帮我看看原因"


def _cli():
    spec = importlib.util.spec_from_file_location("diagnose_proof_hint", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cli = _cli()


def _row(eid, metric, value, row=ROW):
    return EvidenceItem(eid, WL, "%s 那一刻，条目 #8021：%s 的 %s = %s（整行：%s）" % (AT, DB, metric, value, row),
                        category=ENTRY, metric=metric, value=value, objects=(DB,), ts=AT)


def _reset(eid="E9"):
    return EvidenceItem(eid, "record:gaussdb-changes", "统计重置那一刻，变更概况：实例 的 统计重置时刻 = %s" % RESET,
                        category="变更概况", metric=readings.RESET_METRIC, value=RESET, objects=("实例",), ts=RESET)


def _filler(count=10):
    """排在台账前面、篇幅长的体检记录:原先的摘录按台账顺序,到字数上限就截掉后面的白名单读数。"""
    return tuple(EvidenceItem("T%02d" % n, "triage.health", "体检第 %d 项：" % n + "各项指标在正常范围内，" * 12,
                              category="health", metric="check_%d" % n, value=0, objects=("实例",), ts=AT)
                 for n in range(count))


def _ledger(*items, retry_count=0):
    ledger = EvidenceLedger("20261216-140500-abcdefabcdef", "inst__db", "openGauss 主备", items=tuple(items),
                            query_text=QUERY)
    return replace(ledger, started_at=time.time(), retry_count=retry_count)


def _proof_ledger(retry_count=0):
    return _ledger(*_filler(), _row("E2", "confl_snapshot", 412), _row("E3", "confl_lock", 3), _reset(),
                   retry_count=retry_count)


def _render(tmp_path, monkeypatch, capsys, ledger):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    monkeypatch.delenv("GSDB_RENDER_CALL", raising=False)
    path = save_ledger(ledger)
    raw = {"status": "confirmed", "actions": [], "root_causes": [{
        "title": "备库查询被取消", "primary_object": DB, "evidence_ids": ["E2"],
        # 时段依据没写:v1.7.7 P3 起问反复出现的问题时这一行读数本身就能当时段依据,退回要换个没填的条件来触发
        "confirm_check": {"exists_ids": ["E2"], "time_match_ids": [], "magnitude_ids": ["E2"],
                          "chain_closed_ids": ["E2"]}}]}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(raw)))
    _cli().main(["render", "--ledger", str(path), "--judgment", "-"])
    return capsys.readouterr().err


def _excerpt(err):
    return err.split("台账原文：", 1)[1]


# ── 有现成组合 ────────────────────────────────────────────────────

def test_the_rejection_gives_the_checked_combination_instead_of_the_potential_hint(tmp_path, monkeypatch, capsys):
    err = _render(tmp_path, monkeypatch, capsys, _proof_ledger())
    assert "第 1 次退回" in err and cli.POTENTIAL_HINT not in err
    (hint,) = gate.proof_hint_lines(gate.breakdown_proof(_proof_ledger()))
    assert hint in err
    assert '"exists_ids": ["E2"], "time_match_ids": ["E9"], "magnitude_ids": ["E2"], "chain_closed_ids": ["E2"]' in hint
    assert 'primary_object 写 "datname=orders"' in hint and 'evidence_ids 含 ["E2"]' in hint
    assert "下一步" in hint and "不必为它另提白名单申请" in hint


def test_the_excerpt_lists_the_combination_and_whitelist_readings_first(tmp_path, monkeypatch, capsys):
    excerpt = _excerpt(_render(tmp_path, monkeypatch, capsys, _proof_ledger()))
    assert excerpt.index("[E2]") < excerpt.index("[E9]") < excerpt.index("[E3]")
    assert "[T00]" not in excerpt or excerpt.index("[E3]") < excerpt.index("[T00]")
    order = [it.id for it in gate.excerpt_items(_proof_ledger().items, gate.breakdown_proof(_proof_ledger()))]
    assert order[:3] == ["E2", "E9", "E3"] and order[3:] == ["T%02d" % n for n in range(10)]


def test_the_last_chance_note_says_submit_the_combination_and_the_combination_follows(tmp_path, monkeypatch, capsys):
    err = _render(tmp_path, monkeypatch, capsys, _proof_ledger(retry_count=1))
    assert cli.LAST_RETRY_PROOF_NOTE in err and cli.LAST_RETRY_NOTE not in err and cli.POTENTIAL_HINT not in err
    assert err.index(cli.LAST_RETRY_PROOF_NOTE) < err.index('"time_match_ids": ["E9"]')
    assert "status=potential" not in cli.LAST_RETRY_PROOF_NOTE and "最后一次" in cli.LAST_RETRY_PROOF_NOTE
    plain = types.SimpleNamespace(is_inspect=False)
    gate2 = [GateViolation("root_causes[0].primary_object", "gate2.causal_support", "所引实测没有指到这个对象")]
    assert cli._potential_hint(plain, gate2, 2, proven=True) == []
    assert cli._potential_hint(plain, gate2, 2) == [cli.POTENTIAL_HINT]
    assert cli._potential_hint(plain, gate2, 1, proven=True) == [cli.LAST_RETRY_PROOF_NOTE]
    assert cli._potential_hint(plain, gate2, 1) == [cli.LAST_RETRY_NOTE], "没有现成组合时最后一次那句照旧"


def test_the_combination_passes_the_gate_as_given():
    ledger = _proof_ledger()
    reading, reset = gate.breakdown_proof(ledger)
    root = StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [{
        "primary_object": reading.objects[0], "title": "confl_snapshot=412", "evidence_ids": [reading.id],
        "confirm_check": {"exists_ids": [reading.id], "time_match_ids": [reset.id], "magnitude_ids": [reading.id],
                          "chain_closed_ids": [reading.id]}}]}).confirmed_root_causes()[0]
    assert list(grounding.proof_errors(root, ledger)) == []


# ── 没有现成组合:与之前一致 ────────────────────────────────────────

def test_a_total_conflicts_count_keeps_the_old_rejection(tmp_path, monkeypatch, capsys):
    ledger = _ledger(*_filler(), _row("E2", "conflicts", 415, row=TOTAL), _reset())
    assert gate.breakdown_proof(ledger) is None
    err = _render(tmp_path, monkeypatch, capsys, ledger)
    assert cli.POTENTIAL_HINT in err and "confirm_check 照这个组合填" not in err, "只有合计、没有分项:照旧只能交潜在根因"


def test_an_old_bulk_with_a_recent_minority_gets_no_combination():
    bulk = "datname=orders，confl_snapshot=5000，confl_lock=400，confl_bufferpin=0，confl_deadlock=0"
    old = EvidenceItem("E9", "record:gaussdb-changes", "统计重置那一刻，变更概况：实例 的 统计重置时刻 = 2026-11-16 14:05:00",
                       category="变更概况", metric=readings.RESET_METRIC, value="2026-11-16 14:05:00", objects=("实例",),
                       ts="2026-11-16 14:05:00")
    assert gate.breakdown_proof(_ledger(_row("E2", "confl_snapshot", 5000, row=bulk), old)) is None
    assert gate.proof_hint_lines(None) == []


def test_without_whitelist_readings_the_excerpt_keeps_the_ledger_order():
    items = _filler(3)
    assert [it.id for it in gate.excerpt_items(items)] == ["T00", "T01", "T02"]
    unconfirmed = replace(items[0], confirmed=False)
    assert [it.id for it in gate.excerpt_items((unconfirmed,) + items[1:])] == ["T01", "T02"]


def test_the_hint_carries_no_scene_words():
    assert not any(word in gate.PROOF_HINT for word in ("评测", "mock", "题号", "备库", "冲突"))
