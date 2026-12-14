"""巡检回执末尾的判断模板按潜在根因预填(v1.7.0);诊断路径不变。

原先模板把首诊的全部候选都写成 confirmed、处置带止血 + 首选,巡检照抄就把每个候选都交成已确证根因;而巡检档证据门
(inspect.single_source)要求已确证根因有库内、库外两类来源,首诊候选全是库内实测,照抄必被退回一轮。钉住:
  1. 有画像(巡检)时原本出 confirmed 的模板改出 potential:每个根因带 missing,写明只有库内实测、去哪补库外来源;
     处置照旧是「止血 + 首选」(定级按处置优先级,不因预填方式变化);
  2. 标题写明按潜在根因预填、补到库外来源并引用后改 confirmed;提交块完整、不超预算、过证据门(含巡检档);
  3. 首诊之后的提交块(ledger_submission,plan-branch / record 之后用)在巡检台账上同样按潜在根因预填;
  4. 诊断路径(runtime,没有画像)一字不改。
"""
import dataclasses
import json
import types

import pytest

from common.evidence.ledger import from_triage_pack
from common.evidence.submission import prepare_submission
from common.inspect.profile import Profile
from common.triage import pack, running_sql, summary
from common.triage.candidates import action_candidates
from test_triage_running_mem_units import IO_Q, R_PID, Runner  # noqa: E402

PROFILE = Profile("L2", False, frozenset({"io", "lock"}), (), "线索点名读写")


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(running_sql, "SAMPLE_INTERVAL_S", 0.0)


def _triage(tmp_path, profile):
    return pack.collect_triage(Runner([("cpu", "read")]), query_text="" if profile else IO_Q,
                               env_profile=types.SimpleNamespace(param_layer={}), profile=profile,
                               kb_dir=tmp_path / "missing", detail_dir=tmp_path)


def _block_json(block):
    return json.loads(block.rstrip("\n").split("\n")[-2])


def test_runtime_keeps_the_confirmed_template(tmp_path):
    result = _triage(tmp_path, None)
    tpl = summary.build_judgment_template(result)
    assert tpl["status"] == "confirmed" and "missing" not in tpl["root_causes"][0]
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    assert summary.SUBMIT_TITLE + "：" in out and "潜在根因预填" not in out


def test_inspection_prefills_potential_with_the_same_actions(tmp_path):
    runtime = summary.build_judgment_template(_triage(tmp_path / "a", None))
    result = _triage(tmp_path / "b", PROFILE)
    tpl = summary.build_judgment_template(result)
    assert tpl["status"] == "potential"
    (root,) = tpl["root_causes"]
    assert root["missing"] == summary.INSPECT_MISSING and root["primary_object"] == "pid=" + R_PID
    assert [a["candidate_id"].split("-", 2)[-1] for a in tpl["actions"]] == \
        [a["candidate_id"].split("-", 2)[-1] for a in runtime["actions"]]                 # 处置照旧:止血 + 首选
    fix = next(c for c in action_candidates(result) if c["candidate_id"] == tpl["actions"][0]["candidate_id"])
    assert fix["action"]["priority"] == "P0"


def test_inspection_block_names_the_prefill_fits_and_passes_both_gates(tmp_path):
    result = _triage(tmp_path, PROFILE)
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    assert len(out.encode("utf-8")) <= summary.stdout_budget(result) and out.rstrip("\n").endswith("JSON")
    assert summary.INSPECT_SUBMIT_TITLE + "：" in out
    sample = json.loads(out.rstrip("\n").split("\n")[-2])
    assert sample["status"] == "potential" and sample["root_causes"][0]["missing"] == summary.INSPECT_MISSING
    ledger = from_triage_pack(result)
    for led in (ledger, dataclasses.replace(ledger, inspect={"topics": sorted(PROFILE.topics), "level": "L2"})):
        checked = prepare_submission(led, sample)
        assert checked.result.ok, checked.result.violations


def test_wait_titles_get_the_prefill_note():
    assert summary.inspect_title(summary.SUBMIT_TITLE) == summary.INSPECT_SUBMIT_TITLE
    noted = summary.inspect_title(summary.PLAN_PENDING_TITLE)
    assert noted.startswith(summary.PLAN_PENDING_TITLE[:-1]) and noted.endswith("；本模板按潜在根因预填）")


def test_ledger_submission_on_an_inspection_ledger_prefills_potential(tmp_path):
    result = _triage(tmp_path, PROFILE)
    ledger = dataclasses.replace(from_triage_pack(result), inspect={"topics": sorted(PROFILE.topics), "level": "L2"})
    choices = action_candidates(result)
    sample = _block_json(summary.ledger_submission(ledger, "/tmp/l.json", "h", choices))
    assert sample["status"] == "potential" and sample["root_causes"][0]["missing"] == summary.INSPECT_MISSING
    assert prepare_submission(ledger, sample).result.ok
    runtime = _triage(tmp_path / "r", None)
    plain = _block_json(summary.ledger_submission(from_triage_pack(runtime), "/tmp/l.json", "h",
                                                  action_candidates(runtime)))
    assert plain["status"] == "confirmed"
