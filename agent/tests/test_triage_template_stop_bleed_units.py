"""默认判断模板给已确证根因带上 P0 止血(common/triage/summary.py,1.6.1-r2)。

机制:模板原先每个根因只带首选处置。首选是复查(P1)、同根因另有 P0 止血(如经审批临时调参)时,模型照抄模板提交,
写作素材里就没有止血。现在已确证出口的默认模板两条都带,止血排前(紧凑模板超预算裁剪时先留);
根治类 P0 不算止血;潜在根因出口照旧只带首选。
"""
import json
import types

import pytest

from common.evidence.ledger import from_triage_pack
from common.evidence.submission import prepare_submission
from common.triage import pack, running_sql, summary
from test_triage_session_mix_units import STUCK, Runner, _commit  # noqa: E402


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(running_sql, "SAMPLE_INTERVAL_S", 0.0)


def _triage(tmp_path, setting):
    env = types.SimpleNamespace(param_layer={"synchronous_commit": setting} if setting else {})
    snapshot = [_commit(n, "app-a") for n in range(15)]
    return pack.collect_triage(Runner(snapshot), query_text=STUCK, env_profile=env, kb_dir=tmp_path / "missing",
                               detail_dir=tmp_path)


def test_confirmed_template_carries_the_stop_bleed_before_the_check_and_passes_the_gate(tmp_path):
    result = _triage(tmp_path, "on")
    (cause,) = result.candidate_causes
    cid = cause["candidate_id"]
    tpl = summary.build_judgment_template(result)
    assert tpl["status"] == "confirmed"
    assert [a["candidate_id"] for a in tpl["actions"]] == ["A-%s-GUC" % cid, "A-%s-CHECK" % cid]
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    sample = json.loads(out.rstrip("\n").split("\n")[-2])
    checked = prepare_submission(from_triage_pack(result, query_text=STUCK), sample)
    assert checked.result.ok, checked.result.violations
    assert {a.candidate_id for a in checked.judgment.actions} == {"A-%s-GUC" % cid, "A-%s-CHECK" % cid}


def test_no_stop_bleed_option_keeps_the_single_first_choice(tmp_path):
    result = _triage(tmp_path, "")
    (cause,) = result.candidate_causes
    tpl = summary.build_judgment_template(result)
    assert [a["candidate_id"] for a in tpl["actions"]] == ["A-%s-CHECK" % cause["candidate_id"]]


def _row(cid, cause, priority, role=""):
    action = {"priority": priority, **({"role": role} if role else {})}
    return {"candidate_id": cid, "cause_candidate_id": cause, "action": action}


@pytest.mark.parametrize("rows, expected", [
    ([_row("A1", "E1", "P1", "优化"), _row("A2", "E1", "P0", "止血")], ("A1", "A2")),
    ([_row("A1", "E1", "P0", "止血"), _row("A2", "E1", "P0", "止血")], ("A1", None)),       # 首选就是止血:不重复带
    ([_row("A1", "E1", "P1"), _row("A2", "E1", "P0", "根治")], ("A1", None)),               # 根治类 P0 不算止血
    ([_row("A1", "E2", "P1"), _row("A2", "E2", "P0", "止血")], (None, None)),               # 别的根因的不算
])
def test_root_choices(rows, expected):
    first, stop_bleed = summary._root_choices(rows, "E1")
    assert (first and first["candidate_id"], stop_bleed and stop_bleed["candidate_id"]) == expected
