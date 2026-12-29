"""触发原文点名的指标:读数写进首诊回执,写作素材单列一节、不进正文禁提。样例是通用假名字。"""
import types

import pytest

from common.evidence import inspect_writing as iw
from common.evidence import renderer
from common.evidence.gate import GateResult
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.evidence.submission import Submission
from common.inspect import analysis, asked, facts, flow, receipt, rounds

CPU = "原文点名的CPU：平台监控 sys001_cpu_usage 节点 node-1 在 2030-01-03 10:05:00 到 2030-01-03 10:25:00 最高 93.4%（2030-01-03 10:15:00）"
VALUES = {"role": asked.ROLE, "key": "db_cpu", "label": "CPU", "unit": "%", "low": False, "peak": 93.4,
          "peak_at": "2030-01-03 10:15:00", "begin": "2030-01-03 10:05:00", "end": "2030-01-03 10:25:00",
          "asked_at": "2030-01-03 11:00:00"}


def _ledger():
    lock = EvidenceItem(id="E1", source="triage.lock_chain", summary="阻塞根会话 4321 挡住 160 个等待会话", category="lock",
                        metric="root_waiters", value=160, objects=("4321",), ts="2030-01-03 10:15:00")
    cpu = EvidenceItem(id="E2", source="api:api.tpops.monitor.metrics", summary=CPU, category="inspect",
                       metric="phenomenon", value=VALUES, ts="2030-01-03 10:15:00")
    mark = {"session_id": "s", "window": {"begin": "2030-01-03 10:05:00", "end": "2030-01-03 10:25:00"}}
    return EvidenceLedger(ledger_id="L-a", instance_key="k", env_summary="示例实例｜主库", items=(lock, cpu),
                          query_text="10:15 CPU 高", inspect=mark)


def _brief(ledger):
    judgment = StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [{
        "id": "RC1", "title": "阻塞根会话 4321 挡住 160 个等待会话", "primary_object": "4321", "app_view": "请求排队",
        "db_mechanism": "持锁会话挡住后续请求", "evidence_ids": ["E1"],
        "confirm_check": {k: ["E1"] for k in ("exists_ids", "time_match_ids", "magnitude_ids", "chain_closed_ids")}}]})
    return renderer.render_writing_brief(ledger, Submission(judgment, GateResult(True), (), ledger, None))


def test_uncited_named_metric_is_listed_in_its_own_section_and_not_banned():
    text = _brief(_ledger())
    head = text.index(iw.ASKED_HEAD)
    assert "[E2]" in text[head:] and "93.4%" in text[head:]
    banned = text.split("### 正文禁提", 1)[1] if "### 正文禁提" in text else ""
    assert CPU not in banned


def test_material_has_no_section_when_nothing_was_named():
    ledger = _ledger()
    plain = EvidenceLedger(**{**ledger.__dict__, "items": ledger.items[:1]})
    assert iw.ASKED_HEAD not in _brief(plain)


@pytest.fixture
def gathered():
    fact = facts.Fact("api:api.tpops.monitor.metrics", CPU, facts.SLOT_PHENOMENON, at="2030-01-03 10:15:00", values=VALUES)
    one = rounds.RoundOne(asked=asked.Checked((fact,), ("内存",)), failures=("点名指标：内存没有取到读数",))
    return flow.Gathered(one, None, analysis.Bridged("profile"), None)


def test_named_metric_readings_go_into_the_ledger_and_missing_ones_are_reported(gathered):
    assert [f.summary for f in flow._facts(gathered)] == [CPU]
    names, lines = flow._unchecked(gathered)
    assert "asked_metrics" in names and "点名指标：内存没有取到读数" in lines


def test_receipt_tells_the_agent_what_was_asked_and_what_it_read():
    head = receipt.Head(instance="10.1.2.3", db="orderdb", role="主库", version="", level="L1", level_reason="", limit_s=300,
                        cutoff_s=200, elapsed_s=1, slot_line="", work="/w", ledger_path="/l", handle="h", script_path="/s",
                        asked="10:05–10:25 最高 CPU 93.4%")
    text = "\n".join(receipt._head_lines(head, 8))
    assert "触发原文点名的指标：10:05–10:25 最高 CPU 93.4%" in text
    empty = "\n".join(receipt._head_lines(types.SimpleNamespace(**{**head.__dict__, "asked": ""}), 8))
    assert "点名的指标" not in empty
