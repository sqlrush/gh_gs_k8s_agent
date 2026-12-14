"""runtime 不受影响:不带巡检标记的诊断台账,序列化、渲染截止线、写作素材、证据门、同行复核都与 1.6.2 一致;
巡检相关的分支只认台账上的巡检标记。"""
import json

from common.evidence import inspect_writing, renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.triage import budget


def _plain():
    return EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="e", query_text="昨天下午为什么慢",
                          items=(EvidenceItem(id="E1", source="triage.cpu_rank", summary="CPU 排行"),))


def test_plain_ledger_serialises_without_inspect_key():
    plain = _plain()
    data = plain.to_dict()
    assert "inspect" not in data and not plain.is_inspect
    again = EvidenceLedger.from_dict(json.loads(json.dumps(data)))
    assert again.to_dict() == data and not again.is_inspect


def test_inspect_mark_round_trips():
    marked = EvidenceLedger.from_dict({**_plain().to_dict(), "inspect": {"session_id": "ses_x", "deadline_s": 300}})
    assert marked.is_inspect and marked.to_dict()["inspect"] == {"session_id": "ses_x", "deadline_s": 300}


def test_diagnosis_budget_constants_unchanged():
    assert budget.RENDER_DEADLINE_S == budget.ANALYSIS_RENDER_DEADLINE_S
    assert renderer.render_deadline_s(_plain()) == renderer.render_deadline_for(
        renderer.question_class(_plain().query_text), compound=False)


def test_writing_views_skip_inspect_tweaks_for_plain_ledger(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("诊断台账不应拿到巡检写作微调")
    monkeypatch.setattr(inspect_writing, "instructions", boom)
    monkeypatch.setattr(inspect_writing, "fact_lines", boom)
    md, _sections = renderer.render_writing_views(_plain(), StructuredJudgment.from_dict({"status": "healthy"}))
    assert inspect_writing.NO_READER_LINE not in md


def test_inspect_ledger_gets_tweaks():
    marked = EvidenceLedger.from_dict({**_plain().to_dict(), "inspect": {"session_id": "ses_x", "sparse": True}})
    md, _sections = renderer.render_writing_views(marked, StructuredJudgment.from_dict({"status": "healthy"}))
    assert inspect_writing.NO_READER_LINE in md and inspect_writing.SPARSE_LINE in md


def test_ledger_topics_only_for_inspect():
    assert _plain().topics is None
    marked = EvidenceLedger.from_dict({**_plain().to_dict(), "inspect": {"session_id": "s", "topics": ["lock", "cpu"]}})
    assert marked.topics == frozenset({"lock", "cpu"})
    no_topics = EvidenceLedger.from_dict({**_plain().to_dict(), "inspect": {"session_id": "s"}})
    assert no_topics.topics is None


def _spy_topics(monkeypatch):
    """所有按台账算候选原因的调用点都记下传进来的 topics(诊断台账应为 None,巡检台账应为画像主题)。"""
    from common.evidence import corrections, submission
    from common.triage import candidates, summary
    real, seen = candidates.candidate_causes, []

    def spy(items, **kw):
        seen.append(kw.get("topics"))
        return real(items, **kw)
    for module in (candidates, submission, corrections, renderer, summary):
        monkeypatch.setattr(module, "candidate_causes", spy)
    return seen


def _drive(ledger):
    from common.evidence.submission import prepare_submission
    from common.triage.summary import ledger_submission
    prepare_submission(ledger, {"status": "inconclusive"})
    renderer.render_degraded_inconclusive(ledger)
    ledger_submission(ledger, "/e/k/L1.json", "h1", script_path="/x/inspect.py")


def test_candidate_calls_pass_inspect_topics(monkeypatch):
    seen = _spy_topics(monkeypatch)
    _drive(_plain())
    assert seen and set(seen) == {None}                        # 诊断台账:与 1.6.2 一样按原话
    seen.clear()
    marked = EvidenceLedger.from_dict({**_plain().to_dict(), "query_text": "当前版本是多少",
                                       "inspect": {"session_id": "s", "topics": ["cpu", "lock"]}})
    _drive(marked)
    assert seen and set(seen) == {frozenset({"cpu", "lock"})}  # 巡检台账:按画像,不按原话拦搜索类短问题
