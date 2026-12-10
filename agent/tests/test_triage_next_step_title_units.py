"""停止评估是 CONTINUE、原因里写着必须先做的下一步时,首诊模板标题不再写「照抄即提交」(1.6.1-r2)。

缘由(评测复核):主库上卡在备机回放时,停止评估是 CONTINUE、下一步是「登录那台备库再首诊」,首诊末尾的
inconclusive 模板标题却仍是「整段照抄执行即提交」,模型不看停止评估那一行、照抄就交了 inconclusive,不去备库。
现在这类 CONTINUE 在 triggered_rules 里记 RULE_NEXT_STEP_FIRST,标题换成「先按上方下一步执行,取到结果后再交」;
已经收口的、CONTINUE 但没有必须先做的下一步的,标题不变。节点名、别名都是虚构的,不连库。
"""
import functools
from types import SimpleNamespace

import pytest

from common.env_profile import standby_probe
from common.triage import budget, pack, replication, summary
from test_triage_replay_conflict_units import _primary_rows, _probe, _render, _triage  # noqa: E402


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(replication, "_sleep", lambda _s: None)
    monkeypatch.setattr(standby_probe, "_current_conn", lambda: None)


def test_stuck_on_standby_replay_template_says_do_the_next_step_first(tmp_path, monkeypatch):
    probe = _probe({"192.0.2.2": "node_a", "192.0.2.3": "node_b"})
    monkeypatch.setattr(pack.trepl, "observe", functools.partial(replication.observe, probe=probe))
    _, result = _triage(tmp_path, _primary_rows(), role="primary")
    stop = result.stop_decision
    assert not stop.should_stop and budget.RULE_NEXT_STEP_FIRST in stop.triggered_rules
    out, _ = _render(result)
    assert "停止评估：CONTINUE — 下一步：卡在备机回放" in out
    assert summary.NEXT_STEP_TITLE in out and "照抄执行即提交" not in out


def test_evidence_named_in_the_stop_reason_is_listed_first_and_survives_trimming(tmp_path, monkeypatch):
    """停止评估写「备节点与登录别名见 [Ex]」时,那条实测排在证据最前:摘要被裁时别名仍在,模型照着就能登录备库。"""
    probe = _probe({"192.0.2.2": "node_a", "192.0.2.3": "node_b"})
    monkeypatch.setattr(pack.trepl, "observe", functools.partial(replication.observe, probe=probe))
    _, result = _triage(tmp_path, _primary_rows(), role="primary")
    stuck = next(ev for ev in result.evidence if ev.source == replication.STUCK_SOURCE)
    assert "[%s]" % stuck.id in result.stop_decision.reason
    assert summary._stop_refs(result)[0] == stuck.id
    assert summary._evidence_lines(result)[0].startswith("- [%s]" % stuck.id)
    tight = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h", max_bytes=1500)
    assert "- [%s]" % stuck.id in tight and "…（详见明细）" in tight
    # 点名的那条另给一段预算:现场长句(别名说明 + 回放段读数)排最前时不至于把其余实测全挤掉
    assert summary.stdout_budget(result) == summary.MAX_SUMMARY_BYTES + summary.EXTRA_PER_CANDIDATE_BYTES
    out, _ = _render(result)
    assert "- [%s]" % stuck.id in out and len(out.encode("utf-8")) <= summary.stdout_budget(result)


def test_stop_refs_reads_ids_in_order_without_duplicates():
    stop = budget.StopDecision(should_stop=False, code="", reason="见 [E7]；另见 [E3] 与 [E7]", triggered_rules=())
    assert summary._stop_refs(SimpleNamespace(stop_decision=stop)) == ["E7", "E3"]
    assert summary._stop_refs(SimpleNamespace(stop_decision=None)) == []


def test_budget_unchanged_when_the_stop_reason_names_no_evidence():
    stop = budget.StopDecision(should_stop=False, code="", reason="尚未完全收敛", triggered_rules=())
    plain = SimpleNamespace(stop_decision=stop, evidence=(), candidate_causes=[])
    assert summary.stdout_budget(plain) == summary.MAX_SUMMARY_BYTES


def _pack(should_stop, rules=(), branches=()):
    stop = budget.StopDecision(should_stop=should_stop, code="" if not should_stop else budget.STOP_EXPLAINED,
                               reason="r", triggered_rules=tuple(rules))
    plan = SimpleNamespace(branches=tuple(branches)) if branches else None
    return SimpleNamespace(dispatch_plan=plan, stop_decision=stop, query_text="", evidence=(), candidate_causes=[])


def test_title_only_changes_for_a_continue_with_a_required_next_step():
    assert summary._wait_title(_pack(False, [budget.RULE_NEXT_STEP_FIRST])) == summary.NEXT_STEP_TITLE
    assert summary._wait_title(_pack(False)) == ""                      # CONTINUE 但没有必须先做的下一步:原标题
    assert summary._wait_title(_pack(True, [budget.RULE_NEXT_STEP_FIRST])) == ""   # 已收口:原标题
    branch = SimpleNamespace(skill="gaussdb-lockwait")
    assert summary._wait_title(_pack(False, [budget.RULE_NEXT_STEP_FIRST], [branch])) == summary.BRANCH_PENDING_TITLE
    assert "照抄执行即提交" not in summary.NEXT_STEP_TITLE and "下一步" in summary.NEXT_STEP_TITLE
