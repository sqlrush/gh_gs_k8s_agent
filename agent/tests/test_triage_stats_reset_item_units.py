"""首诊把统计重置时刻记成台账里可引用的一条(v1.7.2 rc9,common/triage/changes.reset_fields、pack._with_stats_reset)。

原先统计重置时刻只进时间线,引用不了;证据门的现成组合(分项读数配统计重置时刻作时间吻合)因此出不来。守这几条:
  · 写法与 gaussdb-changes 记的那条相同(类别、指标、对象、摘要),readings.stats_reset 认得它;
  · 时刻取库给出的钟点到秒(带小数秒、时区、T 分隔的都只取钟点),没取到、认不出时不记,不猜;
  · 排在全部证据之后:原有编号不变;来源另起名字,不与「triage.changes」那条混在一起;
  · 有了它,台账里的分项悬殊读数就有现成组合(照填能过证据门)。
样例是手工构造的,取值与任何回放场景无关。
"""
from types import SimpleNamespace

from common.evidence import proof_combo, readings
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.skillrecord import changes as rchanges
from common.triage import changes as tchanges
from common.triage.pack import TriageEvidence, _with_stats_reset

RESET = "2026-12-07 06:53:00"
AT = "2026-12-16 14:05:00"


def _report(raw):
    return SimpleNamespace(stats_reset=raw)


def test_the_item_has_the_same_shape_as_the_changes_record():
    fields = tchanges.reset_fields(_report(RESET))
    (record,) = [it for it in rchanges.convert({"hours": 24, "stats_reset": RESET}) if it["metric"] == fields["metric"]]
    for key in ("category", "metric", "value", "summary", "ts"):
        assert fields[key] == record[key], key
    assert list(fields["objects"]) == record["objects"]
    assert tchanges.RESET_METRIC == readings.RESET_METRIC and fields["source"] != "triage.changes"


def test_the_time_keeps_the_database_clock_to_the_second():
    for raw in ("2026-12-07 06:53:00.123456+08", "2026-12-07T06:53:00+00:00", "2026-12-07 06:53"):
        assert tchanges.reset_fields(_report(raw))["value"] == RESET, raw
    for raw in ("", None, "未知", "12-07 06:53"):
        assert tchanges.reset_fields(_report(raw)) is None, raw
    assert tchanges.reset_fields(None) is None


def test_it_goes_after_all_evidence_and_keeps_the_numbering():
    evidence = (TriageEvidence("E2", "triage.lock_history_coverage", "environment", "覆盖说明"),
                TriageEvidence("E1", "triage.time_model", "time_model", "总耗时"))
    out = _with_stats_reset(evidence, _report(RESET))
    assert out[:2] == evidence and out[2].id == "E3" and out[2].metric == readings.RESET_METRIC
    assert _with_stats_reset(evidence, _report("")) == evidence
    assert _with_stats_reset(evidence, None) == evidence


def test_the_triage_item_makes_the_breakdown_combination_available():
    row = "datname=ledgerdb，confl_snapshot=412，confl_lock=3，confl_bufferpin=0，confl_deadlock=0"
    reading = EvidenceItem("E2", "record:gaussdb-whitelist run",
                           "此刻（检查于 %s），条目 #6348：datname=ledgerdb 的 confl_snapshot = 412（整行：%s）" % (AT, row),
                           category="白名单条目 #6348 分项", metric="confl_snapshot", value=412,
                           objects=("datname=ledgerdb",), ts=AT)
    fields = tchanges.reset_fields(_report(RESET))
    reset = EvidenceItem("E3", fields["source"], fields["summary"], category=fields["category"], metric=fields["metric"],
                         value=fields["value"], objects=fields["objects"], ts=fields["ts"])
    window = {"mode": "window", "begin": "2026-12-16 13:50:00", "end": "2026-12-16 14:30:00"}

    def ledger(*items):
        return EvidenceLedger("L", "k", "", items=items, query_text="这几天报表查询老是被取消", eval_window=window)

    assert readings.stats_reset([reset]) == (RESET, ("E3",))
    assert proof_combo.ready_proof(ledger(reading)) is None
    combo = proof_combo.ready_proof(ledger(reading, reset))
    assert combo.kind == proof_combo.KIND_BREAKDOWN and combo.check.time_match_ids == ("E3",)


def test_a_single_old_cumulative_reading_still_gets_no_combination():
    bulk = "datname=ledgerdb，confl_snapshot=5000，confl_lock=400，confl_bufferpin=0，confl_deadlock=0"
    reading = EvidenceItem("E2", "record:gaussdb-whitelist run",
                           "此刻（检查于 %s），条目 #6348：datname=ledgerdb 的 confl_snapshot = 5000（整行：%s）" % (AT, bulk),
                           category="白名单条目 #6348 分项", metric="confl_snapshot", value=5000,
                           objects=("datname=ledgerdb",), ts=AT)
    fields = tchanges.reset_fields(_report("2026-11-16 14:05:00"))
    reset = EvidenceItem("E3", fields["source"], fields["summary"], category=fields["category"], metric=fields["metric"],
                         value=fields["value"], objects=fields["objects"], ts=fields["ts"])
    ledger = EvidenceLedger("L", "k", "", items=(reading, reset), query_text="这几天报表查询老是被取消",
                            eval_window={"mode": "window", "begin": "2026-12-16 13:50:00", "end": "2026-12-16 14:30:00"})
    assert proof_combo.ready_proof(ledger) is None, "旧账大头、其余各项也不少:有了统计重置时刻也凑不成确证"
