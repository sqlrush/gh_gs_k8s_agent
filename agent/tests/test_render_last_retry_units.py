"""证据门退回提示在只剩一次修正机会时写明「下一次是最后一次」(1.7.2 rc7,diagnose.py _potential_hint)。

原先第二次退回只写「还剩 1 次修正机会」,模型以为这次不过还能再改交 potential,结果最后一次照旧交 confirmed、
直接收口成「还不能确定根因」。现在只剩一次机会时写明:下一次提交是最后一次,不过就不再退回、直接收口;拿不到能把对象和
症状连起来的实测时这次就改交 potential。巡检台账用完机会时按预填的提交块收尾,不出这句。
收口的说法与 _close_out 的先后一致:交已确证根因时先改按潜在根因再核对一次,过了按潜在根因收口,仍不过才是「还不能确定根因」。
"""
import importlib.util
import io
import json
import pathlib
import time
import types
from dataclasses import replace

from common.evidence import save_ledger
from common.evidence.gate import GateViolation
from common.evidence.ledger import EvidenceItem, EvidenceLedger

_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"


def _cli():
    spec = importlib.util.spec_from_file_location("diagnose_last_retry", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cli = _cli()


def _gate2():
    return [GateViolation("root_causes[0].primary_object", "gate2.causal_support", "所引实测没有指到这个对象")]


def test_the_last_chance_note_replaces_the_plain_potential_hint():
    plain = types.SimpleNamespace(is_inspect=False)
    assert cli._potential_hint(plain, _gate2(), 1) == [cli.LAST_RETRY_NOTE]
    assert cli._potential_hint(plain, (), 1) == [cli.LAST_RETRY_NOTE], "只剩一次时不论退回哪条都写明"
    assert cli._potential_hint(plain, _gate2(), 2) == [cli.POTENTIAL_HINT]
    assert cli._potential_hint(plain, (), 2) == []
    inspect = types.SimpleNamespace(is_inspect=True)
    assert cli._potential_hint(inspect, _gate2(), 1) == [cli.POTENTIAL_HINT], "巡检台账按预填的提交块收尾"


def test_the_note_says_what_happens_and_what_to_submit():
    note = cli.LAST_RETRY_NOTE
    assert note.startswith("下一次提交是最后一次") and "不再退回" in note
    first, last = note.index("先改按潜在根因"), note.index("仍不过才收口为「还不能确定根因」")
    assert first < last, "先说按潜在根因收口,再说还不能确定根因"
    assert "直接收口为「还不能确定根因」" not in note, "不能说成不过就直接是还不能确定根因"
    assert "把对象和症状连起来的实测" in note and "status=potential" in note and "missing" in note


def _close_out(monkeypatch, accepted):
    """_close_out 的先后:潜在根因兜底给出结果就按它写作,否则才降级。"""
    calls = []
    monkeypatch.setattr(cli, "_emit_writing", lambda ledger, sub, cat: calls.append(("writing", sub)) or 0)
    monkeypatch.setattr(cli, "_degrade", lambda ledger, v, reason, cited=(), primary=(): calls.append(("degrade", reason)) or 0)
    fallback = lambda: accepted  # noqa: E731
    cli._close_out(types.SimpleNamespace(), (), "已用完修正机会", fallback, None)
    return calls


def test_the_close_out_order_matches_the_note(monkeypatch, capsys):
    accepted = types.SimpleNamespace(ledger=None)
    assert _close_out(monkeypatch, accepted) == [("writing", accepted)]
    assert "已按可能性整理成潜在根因（最多 3 个）" in capsys.readouterr().err
    assert _close_out(monkeypatch, None) == [("degrade", "已用完修正机会")]


def _ledger(retry_count):
    item = EvidenceItem(id="E12", source="record:gaussdb-whitelist run", category="条目 #56", metric="datconnlimit",
                        value=300, objects=("datname=salesdb",), ts="2026-12-17 14:15:04",
                        summary="此刻（检查于 2026-12-17 14:15:04），条目 #56：datname=salesdb 的 datconnlimit = 300")
    ledger = EvidenceLedger(ledger_id="20261217-141453-000000000001", instance_key="i__salesdb", env_summary="测试实例",
                            items=(item,), query_text="新起的服务连不上库，报连接数超限")
    return replace(ledger, started_at=time.time(), retry_count=retry_count)


def _render(tmp_path, monkeypatch, capsys, retry_count):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    monkeypatch.delenv("GSDB_RENDER_CALL", raising=False)
    path = save_ledger(_ledger(retry_count))
    raw = {"status": "confirmed", "actions": [], "root_causes": [{
        "title": "reportdb 库级连接数已达上限", "primary_object": "reportdb 库", "evidence_ids": ["E12"],
        "db_mechanism": "库级连接上限用满，新连接被拒绝。", "confirm_check": {"exists_ids": ["E12"]}}]}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(raw)))
    mod = _cli()
    mod.main(["render", "--ledger", str(path), "--judgment", "-"])
    return capsys.readouterr().err


def test_second_return_says_the_next_submission_is_the_last(tmp_path, monkeypatch, capsys):
    err = _render(tmp_path, monkeypatch, capsys, retry_count=1)
    # 台账里只有上限读数、缺同一对象的用量合计:算缺口,最后一次先给下一步(v1.7.2 rc9)
    assert "第 2 次退回，还剩 1 次修正机会" in err and cli.LAST_RETRY_GAP_NOTE in err
    assert cli.POTENTIAL_HINT not in err


def test_first_return_keeps_the_old_wording(tmp_path, monkeypatch, capsys):
    err = _render(tmp_path, monkeypatch, capsys, retry_count=0)
    assert "第 1 次退回，还剩 2 次修正机会" in err and cli.LAST_RETRY_NOTE not in err
