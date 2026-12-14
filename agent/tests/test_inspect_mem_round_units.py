"""动态内存挤占时补跑内存分析(common/inspect/mem_round.py),以及引用内存挤占的问题项申报下限 P1。

钉住:台账里有过了告警档的内存挤占(triage.running_mem)、还没有内存分析时才补;与 record -- gaussdb-memanalyze snapshot
同一条命令、同一套转换,条目追加进台账(内存上下文在内);做不成说清原因;start 建账时补跑并在回执列出内存上下文,
没做成记进「查不了的部分」;check 时还缺就再补;引用内存挤占的问题项,模型没写优先级也至少 P1。样例是通用假名字。
"""
import json
from types import SimpleNamespace

import pytest

from common import skillrecord
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.inspect import mem_round as mr, severity as sv

SNAP = {"conn": "api/x", "target": "实时快照（Top 20）", "mode": "snapshot", "overall": 2,
        "capability": {"gucs": {"work_mem": "65536"}}, "catalog": {}, "notes": [],
        "dims": [{"dimension": "L2 内存上下文", "available": True, "headline": "Top context：HashBatchContext（14.28 GB，哈希连接）",
                  "source": "view", "headers": ["memory context", "total", "free", "used", "占比", "归类"],
                  "rows": [["HashBatchContext", "14.30 GB", "20 MB", "14.28 GB", "82.7%", "执行器内存（哈希连接）"]]}],
        "findings": [{"dimension": "L2 内存上下文", "code": "MEM_CONTEXT_DOMINANT", "severity": 2,
                      "metric": "context HashBatchContext 占比", "value": "82.7%", "threshold": ">=15%",
                      "evidence": "该 context 已用 14.28 GB，它是执行器内存（哈希连接）", "sql_id": "", "skill": ""}]}
HOG = EvidenceItem(id="E5", source="triage.running_mem", category="sql", metric="running_sql_mem", value=14796.0,
                   ts="2030-01-03 09:37:29", objects=("7001", "99001"),
                   summary="会话 pid=7001 的语句 99001 已执行 1195 秒仍未结束，所在会话此刻占用内存 14.4 GB")


def _ledger(*items):
    return EvidenceLedger("L-m", "k", "e", items=tuple(items), inspect={"work": "", "window": {}})


def _skills(tmp_path):
    entry = tmp_path / "skills" / mr.SKILL / "scripts" / "memanalyze.py"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("# 桩\n", encoding="utf-8")
    return str(tmp_path / "skills")


def _run(seen, payload=SNAP):
    def run(argv, **kw):
        seen.update(argv=list(argv), **kw)
        return SimpleNamespace(stdout=json.dumps(payload), stderr="", returncode=0)
    return run


def test_only_a_memory_squeeze_without_an_analysis_wants_the_round():
    assert mr.wanted(_ledger(HOG)) and not mr.wanted(_ledger())
    analysed, _ids = mr.apply(_ledger(HOG), skillrecord.convert(mr.SKILL, SNAP))
    assert not mr.wanted(analysed)


def test_collect_runs_the_record_command_and_the_context_lands_in_the_ledger(tmp_path):
    seen = {}
    rows = mr.collect(_skills(tmp_path), "h1", 120, env={"GSDB_HOME": "/h"}, run=_run(seen))
    assert seen["argv"][1].endswith("gaussdb-memanalyze/scripts/memanalyze.py") and seen["argv"][2] == "snapshot"
    assert seen["argv"][-2:] == ["--session", "h1"] and seen["env"] == {"GSDB_HOME": "/h"}
    ledger, ids = mr.apply(_ledger(HOG), rows)
    assert ids and any("HashBatchContext" in it.summary for it in ledger.items if it.id in ids)
    assert any("HashBatchContext" in ln for ln in mr.context_lines(ledger))


def test_failures_are_explained_and_nothing_runs_without_a_squeeze(tmp_path):
    with pytest.raises(mr.MemRoundError, match="时间不够"):
        mr.collect(_skills(tmp_path), "h1", 3, run=_run({}))
    with pytest.raises(mr.MemRoundError, match="找不到内存分析脚本"):
        mr.collect(str(tmp_path / "none"), "h1", 120, run=lambda *a, **k: pytest.fail("不该起子进程"))
    ledger, ids, note = mr.supplement(_ledger(HOG), str(tmp_path / "none"), "h1", 120)
    assert ids == () and note.startswith("内存分析：找不到内存分析脚本")
    assert mr.supplement(_ledger(), str(tmp_path / "none"), "h1", 120) == (_ledger(), (), "")


def test_citing_a_memory_squeeze_claims_at_least_p1():
    # 处置被证据门摘掉、模型也没写优先级时,不让过了告警档的内存挤占落到缺省 P2
    j = StructuredJudgment.from_dict({"status": "potential", "actions": [], "root_causes": [
        {"id": "RC1", "title": "报表长查询占用大量动态内存", "primary_object": "7001", "evidence_ids": ["E5"], "missing": "x"}]})
    assert sv.overall(j, _ledger(HOG)) == ("issues", "P1")
    assert sv.overall(j, _ledger(HOG), verdict="recovered") == ("issues", "P2")
    plain = EvidenceItem(id="E5", source="triage.sql_delta", summary="语句变慢", objects=("99001",))
    assert sv.overall(j, _ledger(plain)) == ("issues", "P2")
