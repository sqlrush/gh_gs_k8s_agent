"""v1.7.3 rc8:证据门按潜在根因放行、台账里却已有现成确证组合时,先提示升级一次。

守这几条:
  · 潜在根因引了组合里的读数(或点了组合的对象)、组合按证据门核对过:退回一次(退出码 3),不出素材、不计修正次数,
    说明里带照填的组合;台账记 upgrade_held,每份台账只提示一次,原样再交照常出素材;
  · 已确证、巡检档、没有现成组合、与组合无关、记不进台账时不拦;
  · 「实例」「数据库」这类泛称对象不算点到组合的对象,只认编号交集;
  · 离本轮收尾剩的不够再交一次时不拦,直接出素材;
  · upgrade_held 为假时不落盘,旧台账逐字不变。
名称、数字都是合成输入(分项读数 + 统计重置的组合沿用 test_writing_confirmed_breakdown_units 的夹具)。
"""
import importlib.util
import io
import json
import pathlib
import time
from dataclasses import replace

import pytest

import test_writing_confirmed_breakdown_units as fx
from common.evidence import load_ledger, proof_combo, save_ledger, upgrade_hold
from common.evidence.ledger import EvidenceLedger
from common.evidence.schema import ConfirmCheck
from common.evidence.schema import StructuredJudgment
from common.evidence.submission import prepare_submission

_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"


def _checked(ledger, raw):
    sub = prepare_submission(ledger, raw)
    assert sub.result.ok, sub.result.violations
    return sub.judgment


@pytest.fixture
def marks(monkeypatch):
    saved = []

    def fake_update(_ref, led, fn):
        saved.append(fn(led))
        return saved[-1], None
    monkeypatch.setattr("common.evidence.ledger.update_ledger", fake_update)
    return saved


def test_a_potential_root_on_a_ready_combo_is_held_once(marks):
    ledger = fx._ledger()
    text = upgrade_hold.hold("x.json", ledger, _checked(ledger, fx._potential()))
    assert text.startswith(upgrade_hold.UPGRADE_TITLE) and text.rstrip().endswith(upgrade_hold.UPGRADE_RULE)
    assert "可以按已确证提交" in text and '["E2"]' in text and "[E9]" in text, "带照填的组合"
    assert len(marks) == 1 and marks[0].upgrade_held
    assert upgrade_hold.hold("x.json", marks[0], _checked(marks[0], fx._potential())) == "", "每份台账只提示一次"


def test_naming_the_combo_object_is_enough(marks):
    ledger = fx._ledger()
    other = {"status": "potential", "root_causes": [{
        "primary_object": fx.DB, "title": "统计区间内的冲突计数", "evidence_ids": ["E3"], "missing": "还差逐次对应"}]}
    assert upgrade_hold.hold("x.json", ledger, _checked(ledger, other)).startswith(upgrade_hold.UPGRADE_TITLE)


def test_no_hold_for_confirmed_inspect_or_without_a_combo(marks):
    ledger = fx._ledger()
    assert upgrade_hold.hold("x.json", ledger, _checked(ledger, fx._confirmed())) == "", "已确证不拦"
    inspect = replace(ledger, inspect={"deadline_s": 300})
    assert upgrade_hold.hold("x.json", inspect, StructuredJudgment.from_dict(fx._potential())) == "", "巡检档不拦"
    no_reset = replace(ledger, items=tuple(it for it in ledger.items if it.id != "E9"))
    assert upgrade_hold.hold("x.json", no_reset, StructuredJudgment.from_dict(fx._potential())) == "", "没有现成组合"
    assert marks == []


def test_an_unrelated_potential_root_is_not_held(marks):
    unrelated = StructuredJudgment.from_dict({"status": "potential", "root_causes": [{
        "primary_object": "app.t_other", "title": "另一张表上的锁等待", "evidence_ids": ["E1"], "missing": "还差锁链"}]})
    assert upgrade_hold.hold("x.json", fx._ledger(), unrelated) == "" and marks == []


@pytest.mark.parametrize("combo_obj, root_obj", [("实例", "实例"), ("整个实例", "实例"), ("数据库", "整个 数据库"),
                                                 ("Instance", "instance"), (fx.DB, "实例")])
def test_generic_objects_count_only_by_evidence_ids(marks, monkeypatch, combo_obj, root_obj):
    combo = proof_combo.ReadyProof(proof_combo.KIND_BREAKDOWN, combo_obj, ("E2",),
                                   ConfirmCheck(exists_ids=("E2",), time_match_ids=("E9",)), ())
    monkeypatch.setattr(proof_combo, "ready_proof", lambda _ledger: combo)
    monkeypatch.setattr(proof_combo, "proof_hint_lines", lambda _proof: ["（照填的组合）"])

    def root(ids):
        return StructuredJudgment.from_dict({"status": "potential", "root_causes": [{
            "primary_object": root_obj, "title": "统计区间内的计数", "evidence_ids": list(ids), "missing": "还差逐次对应"}]})
    assert upgrade_hold.hold("x.json", fx._ledger(), root(["E1"])) == "", "泛称对象不算点到组合的对象"
    assert marks == []
    assert upgrade_hold.hold("x.json", fx._ledger(), root(["E1", "E9"])).startswith(upgrade_hold.UPGRADE_TITLE), \
        "引了组合里的编号照样提示"


def test_a_failed_mark_does_not_hold(monkeypatch):
    def boom(*_a):
        raise OSError("只读")
    monkeypatch.setattr("common.evidence.ledger.update_ledger", boom)
    ledger = fx._ledger()
    assert upgrade_hold.hold("x.json", ledger, _checked(ledger, fx._potential())) == ""


def test_the_mark_round_trips_and_is_not_written_when_false():
    plain = fx._ledger()
    assert "upgrade_held" not in plain.to_dict()
    back = EvidenceLedger.from_dict(replace(plain, upgrade_held=True).to_dict())
    assert back.upgrade_held is True
    assert EvidenceLedger.from_dict(dict(plain.to_dict(), upgrade_held="yes")).upgrade_held is False


# ---------------------------------------------------------------- render:先提示一次,原样重交或照组合改交都放行

@pytest.fixture
def diagnose(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    monkeypatch.delenv("GSDB_RENDER_UNTIL_MS", raising=False)
    monkeypatch.delenv("GSDB_RENDER_CALL", raising=False)
    spec = importlib.util.spec_from_file_location("diagnose_upgrade_hold", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _render(mod, path, raw, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(raw, ensure_ascii=False)))
    code = mod.main(["render", "--ledger", str(path), "--judgment", "-"])
    return code, capsys.readouterr().out


def test_render_holds_once_then_lets_the_same_potential_through(diagnose, monkeypatch, capsys):
    path = save_ledger(replace(fx._ledger(), started_at=time.time()))
    code, out = _render(diagnose, path, fx._potential(), monkeypatch, capsys)
    assert code == 3 and out.startswith(upgrade_hold.UPGRADE_TITLE)
    after = load_ledger(str(path))
    assert after.retry_count == 0 and after.upgrade_held, "不计修正次数"
    code, out = _render(diagnose, path, fx._potential(), monkeypatch, capsys)
    assert code == 0 and readings_section(out) and upgrade_hold.UPGRADE_TITLE[:12] not in out


def test_render_takes_the_upgraded_judgment_after_the_hint(diagnose, monkeypatch, capsys):
    path = save_ledger(replace(fx._ledger(), started_at=time.time()))
    assert _render(diagnose, path, fx._potential(), monkeypatch, capsys)[0] == 3
    code, out = _render(diagnose, path, fx._confirmed(), monkeypatch, capsys)
    assert code == 0 and "「确认是 confl_snapshot」" in out


def test_render_does_not_hold_when_time_is_short(diagnose, monkeypatch, capsys):
    path = save_ledger(replace(fx._ledger(), started_at=time.time() - 125))      # 分析类 150 秒,只剩约 25 秒
    code, out = _render(diagnose, path, fx._potential(), monkeypatch, capsys)
    assert code == 0 and readings_section(out) and upgrade_hold.UPGRADE_TITLE[:12] not in out
    assert not load_ledger(str(path)).upgrade_held


def readings_section(out):
    return fx.readings.SECTION_TITLE in out
