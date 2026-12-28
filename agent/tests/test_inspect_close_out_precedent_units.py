"""巡检收口的预填块也走先例豁免(v1.7.7 quality14 H-INS-03 Gy2VNDi)。

现场:告警「数据库活跃会话数过高」,台账 E1 是此刻 161 个会话被 report-svc 的空闲事务根会话挡住。模型三次 render 都交
已确证,第三次(修正机会用完)仍因因果条件引错对象被退回,走收口:自己的判断改潜在根因也不过;台账预填的提交块
(与 inspect.py submit 同一份:首诊候选 E1 按潜在根因预填)只差三条高分先例「请采用先例或说明区别」
(gate4.precedent_not_adopted),预填块不走先例豁免,于是降级成「还不能确定根因」,只给 P2。
钉住:原有的收口(预填块原样过门 → 模型自己的判断改潜在根因 / 先例豁免)都不成时,预填块只差先例没采用的,把这几条先例
记成「关系尚未核清」再过一次门(其余规则照旧核对),过了按它收尾,级别照 severity 规则(此刻正在发生 → P0);
原有收口给得出结果时不抢在它前面;豁免后仍是「查不全」(inconclusive)的不用,照旧降级。
夹具 fixtures/v177/inspect_deadline/ins03_Gy2VNDi:台账(修正次数在用例里改回第三次提交前的 2)、render 之前的 state、
触发、轨迹里 07:53:15Z 那条 render 的判断 JSON。"""
import importlib.util
import io
import json
import pathlib
import shutil
import time
from dataclasses import replace

import pytest

from common.evidence import kb_policy
from common.evidence.ledger import load_ledger
from common.evidence.pack import load_latest
from common.evidence.submission import prepare_submission
from common.inspect import close_out, closing, fallback, health_grade, status as st, workdir

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"
FIXTURE = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "inspect_deadline" / "ins03_Gy2VNDi"
INSTANCE = "10.0.0.9__postgres"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    for name in ("GSDB_RENDER_UNTIL_MS", "GSDB_RENDER_CALL", "GSDB_SESSION"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def _work(home):
    """夹具 → 工作目录与台账:台账的巡检标记指回工作目录,修正次数回到第三次提交之前(2),采集时刻改成刚开始。"""
    state = json.loads((FIXTURE / "state.json").read_text(encoding="utf-8"))
    work = home / "work" / state["session"]["id"]
    work.mkdir(parents=True)
    data = json.loads((FIXTURE / "ledger.json").read_text(encoding="utf-8"))
    data = {**data, "retry_count": 2, "started_at": time.time() - 5, "inspect": {**data["inspect"], "work": str(work)}}
    path = home / "evidence" / "ledger.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    (work / workdir.STATE_FILE).write_text(json.dumps({**state, "ledger": str(path)}, ensure_ascii=False),
                                           encoding="utf-8")
    shutil.copyfile(FIXTURE / "trigger.json", work / workdir.TRIGGER_FILE)
    return work, path


def _diagnose(monkeypatch):
    spec = importlib.util.spec_from_file_location("diagnose_close_out_precedent", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod.gconfig, "resolve", lambda *_a, **_k: object())
    monkeypatch.setattr(mod.ep_store, "instance_key_for", lambda _conn: INSTANCE)
    return mod


def _field_judgment():
    return json.loads((FIXTURE / "judgment.json").read_text(encoding="utf-8"))


def test_prefilled_block_only_misses_the_precedents(home):
    """前提:预填块是首诊候选 E1 的潜在根因,原样过门只差三条先例没采用。"""
    _work_dir, path = _work(home)
    ledger = load_ledger(str(path))
    data = close_out.prefilled_judgment(ledger)
    assert data["status"] == "potential" and data["root_causes"][0]["candidate_id"] == "E1"
    got = prepare_submission(ledger, dict(data), env_profile=health_grade.env_profile_of(ledger.instance_key))
    assert {v.rule for v in got.result.violations} == {kb_policy.NOT_ADOPTED_RULE}
    assert len(kb_policy.pending_precedents(got.result.violations)) == 3
    assert close_out.prefilled_submission(ledger) is None                     # 不豁免时过不了(原有行为)


def test_gy2vndi_last_render_closes_out_with_the_waived_prefilled_block(home, monkeypatch, capsys):
    """命令原样(SKILL.md):render --session <句柄> --ledger <台账> --judgment - ;第三次退回后按预填块收尾,
    结论包是潜在根因,finish 定级 issues / P0(此刻 161 个会话被挡住),不再降级成 P2。"""
    work, path = _work(home)
    mod = _diagnose(monkeypatch)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_field_judgment(), ensure_ascii=False)))
    code = mod.main(["render", "--session", "ez6qsy67p4um", "--ledger", str(path), "--judgment", "-"])
    out = capsys.readouterr()
    assert code == 0, out.err[-1500:]
    assert "已用完修正机会，已按台账预填的提交块收尾。" in out.err
    assert "证据门校验通过" in out.out and "与以下知识库先例的异同尚未核实" in out.out
    pack = load_latest(INSTANCE)
    assert not pack.degraded and pack.judgment.status == "potential"
    assert closing.finish(work)[0] == 0
    done = st.read(work)
    assert (done.status, done.top_severity, done.alert_verdict) == ("issues", "P0", "confirmed")
    _code, text = fallback.run(work)                    # 写正文时到点:兜底照交这份结论(先例豁免见 fallback)
    late = st.read(work)
    assert (late.status, late.top_severity, late.fallback) == ("issues", "P0", True)
    assert "140213876543232" in text and fallback.NO_CONCLUSION not in text


def test_the_old_close_out_still_goes_first(home):
    """原有收口(模型判断改潜在根因 / 先例豁免)给得出结果时用它,豁免后的预填块不抢在前面。"""
    _work_dir, path = _work(home)
    ledger = load_ledger(str(path))
    marker = object()
    chained = close_out.chained(ledger, lambda: marker)
    assert chained() is marker and chained.close_note == ""
    alone = close_out.chained(ledger, lambda: None)
    got = alone()
    assert got is not None and got.result.ok and got.judgment.status == "potential"
    assert alone.close_note == close_out.NOTE
    assert any(c.field == "kb_adoption.unresolved_precedent_ids" for c in got.corrections)


def test_a_waived_prefill_that_is_still_inconclusive_keeps_the_degrade(home, monkeypatch):
    """豁免后仍是「查不全」的预填块不用(收口照旧降级):它不比降级正文多给结论。"""
    _work_dir, path = _work(home)
    ledger = load_ledger(str(path))
    original = close_out.prefilled_judgment(ledger)
    monkeypatch.setattr(close_out, "prefilled_judgment",
                        lambda _ledger: {"status": "inconclusive", "kb_adoption": original["kb_adoption"]})
    chained = close_out.chained(ledger, lambda: None)
    assert chained() is None and chained.close_note == ""


def test_other_violations_are_not_waived(home, monkeypatch):
    """预填块还差别的(这里引了台账里没有的编号)时不豁免,照旧降级。"""
    _work_dir, path = _work(home)
    ledger = load_ledger(str(path))
    original = close_out.prefilled_judgment(ledger)
    broken = {**original, "root_causes": [{**original["root_causes"][0], "evidence_ids": ["E999"]}]}
    monkeypatch.setattr(close_out, "prefilled_judgment", lambda _ledger: dict(broken))
    assert close_out.chained(replace(ledger), lambda: None)() is None
