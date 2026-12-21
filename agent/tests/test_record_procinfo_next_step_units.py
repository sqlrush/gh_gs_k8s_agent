"""v1.7.3 rc8:record 记下「计划条件里调了自定义函数」时,下一步之后另起一行给照抄即可执行的 procinfo 命令
(common/triage/kb_requery.proc_command_lines);sqltune 的条件函数建议改成中文短句、技能名在最前,record 回执截断后
仍留得住。函数名取自台账条目里的计划条件行,认不出不给命令。名称都是合成输入。
"""
import pathlib
import sys
from dataclasses import replace

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))

import evidence as sqltune_evidence  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402
from common.skillrecord.base import truncate  # noqa: E402
from common.triage import kb_requery, phenomena  # noqa: E402

ENTRY = "python3 /x/diagnose.py"
LEDGER = "/x/evidence/k/L1.json"
COND = "Filter: ((a.c3)::text = (s1.f_x($2, '|'::character varying, 2))::text)"
AVAILABLE = ("gaussdb-procinfo", "gaussdb-sqltune")
COMMAND = "%s record --session h1 --ledger %s -- gaussdb-procinfo s1.f_x" % (ENTRY, LEDGER)


@pytest.fixture
def ledger():
    return EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="GaussDB Kernel 505.2.1",
                          query_text="查询变慢", kb_hits={"precedents": []},
                          items=(EvidenceItem("E1", "triage.top_sql", "语句 1 占榜内 CPU 70%"),))


def add(ledger, *summaries):
    start = len(ledger.items) + 1
    items = tuple(EvidenceItem("E%d" % (start + i), "gaussdb-sqltune", s) for i, s in enumerate(summaries))
    return replace(ledger, items=ledger.items + items), items


def lines_for(terms, items, available=AVAILABLE):
    return kb_requery.proc_command_lines(terms, items, entry=ENTRY, ledger_path=LEDGER, session_handle="h1",
                                         available=available)


def test_condition_function_gives_copyable_procinfo_command(ledger):
    led, added = add(ledger, "计划风险：1 的 condition_udf = " + COND)
    hook = kb_requery.record_hook(None, entry=ENTRY, ledger_path=LEDGER, session_handle="h1",
                                  available=lambda: AVAILABLE)
    updated, lines = hook(led, added)
    assert updated == led and lines[0] == phenomena.NEXT_STEP_TITLE
    assert lines[-2:] == [kb_requery.PROC_HINT, COMMAND]


def test_no_command_when_name_unknown_or_skill_missing_or_not_new(ledger):
    led, added = add(ledger, "计划风险：1 的 condition_udf = " + COND)
    assert lines_for((phenomena.UDF_TERM,), [EvidenceItem("E9", "x", "过滤条件里有函数调用")]) == []   # 认不出函数名
    assert lines_for((phenomena.UDF_TERM,), led.items, available=("gaussdb-sqltune",)) == []          # record 用不了
    assert lines_for(("自治事务",), led.items) == []                                                 # 不是这个现象
    again, more = add(led, "计划风险：1 的 condition_udf = " + COND)                               # 已提过:不再给
    hook = kb_requery.record_hook(None, entry=ENTRY, ledger_path=LEDGER, available=lambda: AVAILABLE)
    assert hook(again, more)[1] == []


def test_without_entry_the_hook_keeps_the_old_lines(ledger):
    led, added = add(ledger, "计划风险：1 的 condition_udf = " + COND)
    _, lines = kb_requery.record_hook(None)(led, added)
    assert kb_requery.PROC_HINT not in lines and lines[0] == phenomena.NEXT_STEP_TITLE


def test_sqltune_advice_is_short_chinese_and_survives_receipt_truncation():
    plan = "Seq Scan on t_a a  (cost=0.00..10.00 rows=1 width=8)\n  " + COND
    found = [f for f in sqltune_evidence.scan_plan(plan) if f.kind == "condition_udf"]
    assert len(found) == 1
    advice = found[0].advice
    assert advice.startswith("用 gaussdb-procinfo s1.f_x ") and "VOLATILE" in advice
    assert "gaussdb-procinfo s1.f_x" in truncate(advice)               # record 回执截到 80 字后命令还在
