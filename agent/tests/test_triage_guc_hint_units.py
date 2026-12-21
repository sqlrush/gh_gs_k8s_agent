"""首诊没取到参数变化时在回包里点名补取(common/triage/nextrec.py,v1.7.3 rc8)。

机制(通用):首诊只有给了快照区间才比参数差异,没给时只写「GUC 参数变化未取数」;问题拿平时作对照时,
回包给一条照抄即可执行的 record -- gaussdb-changes 命令补取(该技能会自己挑快照区间)。参数差异已取到、
问题没有对照的说法、record 用不了该技能时不给。名字与读数都是合成的。
"""
from types import SimpleNamespace

from common.triage import nextrec as guc_hint
from common.triage.changes import ChangesReport

ENTRY = "python3 /x/diagnose.py"
LEDGER = "/tmp/ledger-demo.json"
AVAILABLE = ("gaussdb-health", guc_hint.GUC_SKILL)
ASK = "报表从半小时前开始变慢，平时两秒，这两天没发版，怎么回事"


def _pack(query=ASK, measured=("change.recent_ddl", "change.recent_stats")):
    return SimpleNamespace(query_text=query, changes=ChangesReport(hours=24, measured_sources=tuple(measured)))


def test_unmeasured_parameter_changes_with_a_baseline_question_name_the_record_command():
    got = guc_hint.guc_lines(_pack(), ENTRY, "s1", LEDGER, available=AVAILABLE)
    assert got == [guc_hint.GUC_HINT, "%s record --session s1 --ledger %s -- gaussdb-changes" % (ENTRY, LEDGER)]
    assert "未取数" in _pack().changes.count_summary(), "与回包里的变更概况说法一致"


def test_no_hint_when_measured_without_a_baseline_or_when_record_cannot_run_it():
    assert guc_hint.guc_lines(_pack(measured=("change.config_diff",)), ENTRY, "s1", LEDGER, available=AVAILABLE) == []
    assert guc_hint.guc_lines(_pack(query="这条语句现在为什么慢"), ENTRY, "s1", LEDGER, available=AVAILABLE) == []
    assert guc_hint.guc_lines(_pack(), ENTRY, "s1", LEDGER, available=("gaussdb-health",)) == []
    assert guc_hint.guc_lines(SimpleNamespace(query_text=ASK, changes=None), ENTRY, "s1", LEDGER, available=AVAILABLE) == []


def test_baseline_wording():
    for text in ("和昨天同一时间比慢了很多", "之前一直正常", "没有上线过新版本，也没改过配置"):
        assert guc_hint.asks_against_baseline(text), text
    for text in ("大概一刻钟前开始卡住", "现在有没有锁等待"):
        assert not guc_hint.asks_against_baseline(text), text


def test_tail_goes_before_the_submission_block_outside_the_summary_budget():
    tail = guc_hint.guc_tail(_pack(), ENTRY, "s1", LEDGER, available=AVAILABLE)
    assert tail.endswith("-- gaussdb-changes\n") and tail.startswith(guc_hint.GUC_HINT)
    assert guc_hint.guc_tail(_pack(query="现在有没有锁等待"), ENTRY, "s1", LEDGER, available=AVAILABLE) == ""
