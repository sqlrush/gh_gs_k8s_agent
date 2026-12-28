"""巡检收口只修补没过核对的处置,不把整份异常结论降级成 P2(v1.7.8 close_salvage.keep_health)。

现场(1.7.7):复制槽长期不活跃、空闲事务挡住回收这类 P1 巡检题,模型三次 render 都交 issues_found、定级也对,
被退回的只是个别处置的写法 ——
  · H-INS-09 BfqnhJe(对比轮):第三次只差 health_issues[2] 结束会话缺「由 DBA」(gate3.high_risk_disposal);
  · H-INS-02 L88ybRD(第 15 轮):只差 health_issues[5] 的处置「数字或对象找不到」,写作投影把它摘成空串
    (gate3.health_action_unadopted + gate3.empty_text);
  · H-INS-02 kddCwQE(第 15 轮):三条处置被摘空,模型还把 WAL_SLOT_INACTIVE 报成 P0(按实测只有 P1 的依据)。
修正机会用完后收口:台账预填块因首诊命中的无关先例被拒、只剩过不了门的「查不全」;原来的收口挽救把没过的处置清空,
空处置又被报「缺少对应的有效建议」,于是整份降级成「还不能确定根因」,收尾最高只有 P2。
钉住:收口时保留模型的判断,只把没过核对的处置换成按台账实测写的合格写法(与预填块同一套候选),级别取模型申报
与预填的较低者;找不到合格写法的照旧清空;收尾定级 issues / P1。
夹具 fixtures/v177/inspect_closeout/<试次>:台账(修正次数在用例里改回最后一次提交前的 2)、render 之前的 state、
触发、轨迹里最后一次 render 的判断 JSON。
v1.7.8 处置写法放宽之后(test_inspect_disposal_relax_v178_units),BfqnhJe 与 kddCwQE 的最后一次提交原样就过门;
收口修补的用例改用「仍过不了」的写法(_failing:结束会话、删除复制槽都去掉前置条件),修补的逻辑照旧钉住。"""
import importlib.util
import io
import json
import pathlib
import shutil
import time

import pytest

from common.evidence import kb_policy
from common.evidence.close_salvage import DROPPED_ACTION, REPAIRED_ACTION
from common.evidence.ledger import load_ledger
from common.evidence.pack import load_latest
from common.evidence.submission import DefectCloseOut, prepare_submission, salvage_submission
from common.inspect import close_out, closing, health_grade, status as st, submit_block, workdir

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"
FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "inspect_closeout"
INSTANCE = "10.0.0.9__postgres"
CASES = ("ins09_BfqnhJe", "ins02_L88ybRD", "ins02_kddCwQE")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    for name in ("GSDB_RENDER_UNTIL_MS", "GSDB_RENDER_CALL", "GSDB_SESSION"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def _work(home, case):
    """夹具 → 工作目录与台账:巡检标记指回工作目录,修正次数回到最后一次提交之前(2),采集时刻改成刚开始。"""
    fixture = FIXTURES / case
    state = json.loads((fixture / "state.json").read_text(encoding="utf-8"))
    work = home / "work" / state["session"]["id"]
    work.mkdir(parents=True)
    data = json.loads((fixture / "ledger.json").read_text(encoding="utf-8"))
    data = {**data, "retry_count": 2, "started_at": time.time() - 5, "inspect": {**data["inspect"], "work": str(work)}}
    path = home / "evidence" / ("%s.json" % case)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    (work / workdir.STATE_FILE).write_text(json.dumps({**state, "ledger": str(path)}, ensure_ascii=False),
                                           encoding="utf-8")
    shutil.copyfile(fixture / "trigger.json", work / workdir.TRIGGER_FILE)
    return work, path, state


def _judgment(case):
    return json.loads((FIXTURES / case / "judgment.json").read_text(encoding="utf-8"))


# 放宽之后仍过不了的处置写法:高风险动作缺「确认……后」的前置条件(照旧退回)
FAILING = {
    "ins09_BfqnhJe": (2, "需人工执行：由应用方 notify-svc 提交或断开会话 pid 140226871195392，并复查 VACUUM_XMIN_BLOCKED"
                         "（阻塞回收的事务/复制槽数）是否归零。"),
    "ins02_kddCwQE": (0, "由 DBA 删除复制槽 cdc_slot（需人工执行）"),
}


def _failing(case):
    """最后一次提交里换上一条放宽之后仍过不了的处置(L88ybRD 原样就过不了)。"""
    raw = _judgment(case)
    if case in FAILING:
        index, action = FAILING[case]
        raw["health_issues"][index] = {**raw["health_issues"][index], "action": action}
    return raw


def _diagnose(monkeypatch):
    spec = importlib.util.spec_from_file_location("diagnose_close_out_repair", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod.gconfig, "resolve", lambda *_a, **_k: object())
    monkeypatch.setattr(mod.ep_store, "instance_key_for", lambda _conn: INSTANCE)
    return mod


def _first(ledger, case):
    return prepare_submission(ledger, _failing(case), env_profile=health_grade.env_profile_of(ledger.instance_key))


@pytest.mark.parametrize("case, ok", [("ins09_BfqnhJe", True), ("ins02_kddCwQE", True), ("ins02_L88ybRD", False)])
def test_last_render_as_submitted_after_the_disposal_relaxation(home, case, ok):
    """原样的最后一次提交:BfqnhJe(只差「由 DBA」,补上)、kddCwQE(复查后跟「需人工执行」)现在直接过门;
    L88ybRD 的处置里有对不上实测的数字,照旧退回、走收口修补。"""
    _work_dir, path, _state = _work(home, case)
    ledger = load_ledger(str(path))
    got = prepare_submission(ledger, _judgment(case), env_profile=health_grade.env_profile_of(ledger.instance_key))
    assert got.result.ok is ok, [(v.rule, v.field) for v in got.result.violations]


@pytest.mark.parametrize("case", CASES)
def test_last_render_only_misses_disposal_wording(home, case):
    """前提:(仍过不了的)最后一次提交被退回的只有处置写法(没有伪造、结构类退回项)。"""
    _work_dir, path, _state = _work(home, case)
    first = _first(load_ledger(str(path)), case)
    assert not first.result.ok
    assert {v.rule for v in first.result.violations} <= {
        "gate3.high_risk_disposal", "gate3.health_action_unadopted", "gate3.empty_text", "inspect.action_form"}
    assert all(v.field.startswith("health_issues[") for v in first.result.violations)


@pytest.mark.parametrize("case", CASES)
def test_close_out_keeps_the_model_judgment_and_repairs_the_disposals(home, case):
    """复现:1.7.7 的收口回调返回 None(整份降级);现在保留模型判断,只换没过核对的处置。"""
    _work_dir, path, state = _work(home, case)
    ledger = load_ledger(str(path))
    first = _first(ledger, case)
    rescued = salvage_submission(ledger, first, env_profile=health_grade.env_profile_of(ledger.instance_key))
    assert rescued is not None and rescued.result.ok
    assert rescued.judgment.status == "issues_found"
    codes = [h.exemption_code for h in first.judgment.health_issues]
    assert [h.exemption_code for h in rescued.judgment.health_issues] == codes   # 模型报的异常一条不少
    assert any(c.reason == REPAIRED_ACTION for c in rescued.corrections)
    assert all(h.action for h in rescued.judgment.health_issues)
    from types import SimpleNamespace
    decision = closing.decide(ledger, SimpleNamespace(judgment=rescued.judgment, degraded=False), state)
    assert (decision.status, decision.top) == ("issues", "P1")


def test_kddcwqe_model_p0_is_capped_to_the_prefilled_level(home):
    """模型把复制槽报成 P0,所引实测只有 P1 的依据(正在恶化):收口换了处置写法时级别取两者较低的 P1。"""
    _work_dir, path, _state = _work(home, "ins02_kddCwQE")
    ledger = load_ledger(str(path))
    first = _first(ledger, "ins02_kddCwQE")
    assert [h.severity for h in first.judgment.health_issues if h.exemption_code == "WAL_SLOT_INACTIVE"] == ["P0"]
    rescued = salvage_submission(ledger, first)
    slot = [h for h in rescued.judgment.health_issues if h.exemption_code == "WAL_SLOT_INACTIVE"]
    assert [h.severity for h in slot] == ["P1"]
    assert all(h.severity in ("P1", "P2") for h in rescued.judgment.health_issues)


def test_bfqnhje_render_closes_out_as_issues_p1(home, monkeypatch, capsys):
    """命令原样(SKILL.md):render --session <句柄> --ledger <台账> --judgment - ;第三次退回后收口保留模型的判断,
    结论包是巡检异常,finish 定级 issues / P1,不再降级成 P2。"""
    work, path, state = _work(home, "ins09_BfqnhJe")
    mod = _diagnose(monkeypatch)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_failing("ins09_BfqnhJe"), ensure_ascii=False)))
    code = mod.main(["render", "--session", state["handle"], "--ledger", str(path), "--judgment", "-"])
    out = capsys.readouterr()
    assert code == 0, out.err[-1500:]
    assert "已去掉没过核对的部分" in out.err and "本次采证已收口" not in out.err
    pack = load_latest(INSTANCE)
    assert not pack.degraded and pack.judgment.status == "issues_found"
    assert closing.finish(work)[0] == 0
    done = st.read(work)
    assert (done.status, done.top_severity) == ("issues", "P1")


def test_an_issue_without_any_qualified_wording_is_still_cleared(home, monkeypatch):
    """照旧:换不出合格写法(候选全被拒)的那条处置清空,不编造处置;这时空处置仍被退回,整份照旧不挽救。"""
    _work_dir, path, _state = _work(home, "ins02_L88ybRD")
    ledger = load_ledger(str(path))
    monkeypatch.setattr(submit_block, "_actions", lambda *_a, **_k: ["执行 SELECT pg_terminate_backend(1) 结束会话"])
    first = _first(ledger, "ins02_L88ybRD")
    assert salvage_submission(ledger, first) is None


def test_forged_evidence_is_not_repaired(home):
    """引了台账里没有的编号(伪造类 gate5)的判断照旧不挽救,不因能换处置写法就放过。"""
    _work_dir, path, _state = _work(home, "ins09_BfqnhJe")
    ledger = load_ledger(str(path))
    raw = _failing("ins09_BfqnhJe")
    raw["health_issues"][0] = {**raw["health_issues"][0], "evidence_ids": ["E999"]}
    first = prepare_submission(ledger, raw)
    assert not first.result.ok
    assert salvage_submission(ledger, first) is None


def test_prefill_precheck_waives_unrelated_precedents(home):
    """预填的本地预检对首诊命中、与本次信号对不上的先例按「关系尚未核清」核对:原来健康发现的预填全被
    gate4.precedent_not_adopted 拒掉,只剩过不了门的「查不全」。提交块里写明第一次可能因先例退回、原样再交一次。"""
    _work_dir, path, state = _work(home, "ins02_L88ybRD")
    ledger = load_ledger(str(path))
    data = close_out.prefilled_judgment(ledger)
    assert data["status"] == "issues_found"
    assert any(i["exemption_code"] == "WAL_SLOT_INACTIVE" and i["severity"] == "P1" for i in data["health_issues"])
    got = prepare_submission(ledger, dict(data))
    assert {v.rule for v in got.result.violations} == {kb_policy.NOT_ADOPTED_RULE}
    block = submit_block.block(ledger, state, "inspect.py", collect_ok=False)
    assert "第一次 render 若只因这几条先例被退回，原样再交一次" in block


def test_prefill_precheck_does_not_waive_other_violations(home):
    """照旧拦:预检豁免的只是先例没采用,别的退回项(处置写了系统 SQL)照样不过。"""
    _work_dir, path, _state = _work(home, "ins02_L88ybRD")
    ledger = load_ledger(str(path))
    data = close_out.prefilled_judgment(ledger)
    bad = {**data, "health_issues": [{**data["health_issues"][0],
                                      "action": "执行 SELECT pg_drop_replication_slot('cdc_slot') 删除复制槽"}]}
    assert not submit_block._gate_ok(ledger, bad)


def test_chained_tries_the_model_repair_before_the_prefill(home):
    """收口顺序:模型交的是巡检异常时,保留判断的修补排在预填块之前;修补不成才用预填块。"""
    _work_dir, path, _state = _work(home, "ins09_BfqnhJe")
    ledger = load_ledger(str(path))
    first = _first(ledger, "ins09_BfqnhJe")
    chained = close_out.chained(ledger, DefectCloseOut(ledger, first))
    got = chained()
    assert got is not None and got.judgment.status == "issues_found"
    assert ([h.exemption_code for h in got.judgment.health_issues]
            == [h.exemption_code for h in first.judgment.health_issues])
    assert "已去掉没过核对的部分" in chained.close_note


def test_dropped_action_reason_is_kept_for_unfixable_rows():
    """修正记录的两种说法都在(换了写法 / 没换出来清空),给素材「修正记录」一节用。"""
    assert DROPPED_ACTION != REPAIRED_ACTION and "复查" in REPAIRED_ACTION
