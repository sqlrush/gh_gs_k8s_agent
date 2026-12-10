"""render 退回时附一份按本次台账现算、照抄即可提交的判断模板(skills/gaussdb-diagnose/scripts/diagnose.py,1.6.1-r2)。

机制:分支回包里的照抄模板没传回主诊时,退回提示原先只有「可选根因编号 / 可选处置编号」,模型只好手写确证条件,
连退几次直到超时。现在有已核实候选和处置编号时,退回提示在处置编号之后附上与 plan-branch 回包同一条路径生成的模板
(此时直接提交,不要求先收齐别的分支);没有候选、没有处置编号或生成失败时不附,退回提示其余部分逐字不变。
样例是通用假数据,不连接数据库。
"""
import importlib.util
import io
import json
import pathlib
import re
import time

import pytest

from common.evidence import EvidenceLedger, save_ledger

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"


@pytest.fixture
def diagnose(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    spec = importlib.util.spec_from_file_location("diagnose_retry_template", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _render(diagnose, monkeypatch, capsys, path, judgment):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(judgment)))
    code = diagnose.main(["render", "--ledger", str(path), "--judgment=-"])
    return code, capsys.readouterr()


def _template(err):
    """退回提示里附的模板:提示句之后的 render 命令行与下一行的判断 JSON。"""
    lines = err.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("也可以直接照抄"))
    cmd = next(i for i in range(start, len(lines)) if " render " in lines[i])
    return lines[cmd], json.loads(lines[cmd + 1]), lines[cmd + 2]


def _candidate_ledger():
    """一条有已核实候选、也有处置编号的台账:时段对比里读写次数持平、单次 IO 变慢(通用假数据)。"""
    from dataclasses import replace
    from common.triage import wait_event_delta as twed
    from test_triage_wait_event_delta_units import BASE, BASE_EVENTS, CUR, CUR_EVENTS, QUERY

    surge = twed.compare_evidence(twed.event_deltas(CUR_EVENTS, BASE_EVENTS), CUR, BASE)[0]
    return EvidenceLedger("retry", "test", "测试主库", started_at=time.time(), items=(replace(surge, id="E1"),),
                          query_text=QUERY, eval_window={"mode": "window"})


FORGED = {"status": "potential", "root_causes": [{"candidate_id": "E1"}], "actions": [{"candidate_id": "A-E999-FAKE"}]}


def test_a_returned_judgment_carries_a_template_that_passes_the_gate_as_is(diagnose, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GSDB_RENDER_CALL", "retry-call")
    path = save_ledger(_candidate_ledger())
    code, raw = _render(diagnose, monkeypatch, capsys, path, FORGED)
    assert code == 2 and "第 1 次退回" in raw.err
    command, tpl, end = _template(raw.err)
    assert command.startswith("python3 ") and "--ledger %s" % path in command and end == "JSON"
    roots = re.search(r"^可选根因编号：(.+)$", raw.err, re.M).group(1).split("、")
    actions = re.search(r"^可选处置编号：(.+)$", raw.err, re.M).group(1)
    assert tpl["root_causes"] and all(r["candidate_id"] in roots for r in tpl["root_causes"])
    assert all(a["candidate_id"] in actions for a in tpl["actions"])
    assert raw.err.index("可选处置编号：") < raw.err.index("也可以直接照抄") < raw.err.index("台账原文：")
    receipt = json.loads(raw.out.split("GSDB_RENDER_RETRY ", 1)[1].splitlines()[0])
    assert receipt["repair"] in raw.err and "也可以直接照抄" in receipt["repair"]
    code, again = _render(diagnose, monkeypatch, capsys, path, tpl)   # 原样照抄提交
    assert code == 0 and "写作素材" in again.out


def _repair_of(diagnose, monkeypatch, capsys, tmp_path, name):
    path = tmp_path / name
    path.write_text(json.dumps(EvidenceLedger(name, "test", "测试主库", started_at=time.time()).to_dict()))
    code, raw = _render(diagnose, monkeypatch, capsys, path, {"status": "confirmed"})
    assert code == 2
    return raw.err.replace(str(path), "<ledger>")


def test_no_candidate_means_no_template_and_the_rest_of_the_prompt_is_unchanged(diagnose, tmp_path, monkeypatch,
                                                                                  capsys):
    with_hook = _repair_of(diagnose, monkeypatch, capsys, tmp_path, "a.json")
    monkeypatch.setattr(diagnose, "_retry_template", lambda *a, **kw: [])
    without = _repair_of(diagnose, monkeypatch, capsys, tmp_path, "a.json")
    assert "也可以直接照抄" not in with_hook and with_hook == without
    assert "可选根因编号：当前没有已核实的候选" in with_hook


def test_a_failing_template_is_left_out_and_the_return_itself_is_unchanged(diagnose, tmp_path, monkeypatch, capsys):
    baseline_path = save_ledger(_candidate_ledger())
    monkeypatch.setattr(diagnose, "_retry_template", lambda *a, **kw: [])
    _, baseline = _render(diagnose, monkeypatch, capsys, baseline_path, FORGED)
    monkeypatch.undo()
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state2"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))

    def broken(*args, **kwargs):
        raise RuntimeError("模板生成失败")

    monkeypatch.setattr(diagnose.tsummary, "ledger_submission", broken)
    path = save_ledger(_candidate_ledger())
    code, raw = _render(diagnose, monkeypatch, capsys, path, FORGED)
    assert code == 2 and "也可以直接照抄" not in raw.err and "模板生成失败" not in raw.err
    assert raw.err.replace(str(path), "<p>") == baseline.err.replace(str(baseline_path), "<p>")
