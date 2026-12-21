"""首诊的「备库查询被恢复冲突取消」一路(standby_cancel)。

原话里认出这个现象时,首轮并发里多读一次全量参数,挑出 hot_standby_feedback、max_standby_streaming_delay、
max_standby_archive_delay、vacuum_defer_cleanup_age 记成一条带编号的实测,摘要里列出来;不出候选、不改停止码。
认不出这个现象时一次都不多查。
"""
import pytest

from common.env_profile import standby_probe
from common.env_profile.schema import EnvProfile, VersionLayer
from common.evidence.ledger import from_triage_pack
from common.grmp.safe_call import SafeResult
from common.triage import pack, replication, standby_cancel, summary

QUESTION = "备库上的报表查询隔一阵就报 canceling statement due to conflict with recovery，帮我看看怎么回事、怎么处理"
SETTINGS = [
    {"name": "autovacuum", "setting": "on", "unit": "", "source": "default"},
    {"name": "hot_standby_feedback", "setting": "off", "unit": "", "source": "default"},
    {"name": "max_standby_archive_delay", "setting": "3000", "unit": "ms", "source": "configuration file"},
    {"name": "max_standby_streaming_delay", "setting": "3000", "unit": "ms", "source": "configuration file"},
    {"name": "vacuum_defer_cleanup_age", "setting": "0", "unit": "", "source": "default"},
    {"name": "work_mem", "setting": "65536", "unit": "kB", "source": "default"},
]


class Runner:
    def __init__(self, rows):
        self.rows, self.calls = dict(rows), []

    def run(self, name, _values=None):
        self.calls.append(name)
        return self.rows.get(name, [])


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(replication, "_sleep", lambda _s: None)
    monkeypatch.setattr(standby_probe, "_current_conn", lambda: None)


def _triage(tmp_path, rows, *, role="standby", query=QUESTION):
    runner = Runner(rows)
    result = pack.collect_triage(runner, query_text=query, env_profile=EnvProfile(version_layer=VersionLayer(role=role)),
                                 kb_dir=tmp_path / "missing", detail_dir=tmp_path)
    return runner, result


# ---------------------------------------------------------------- 认现象

@pytest.mark.parametrize("question", [
    QUESTION,
    "ERROR: canceling statement due to conflict with recovery DETAIL: User was holding a relation lock for too long.",
    "DETAIL: User query might have needed to see row versions that must be removed.",
    "只读备库上的统计查询经常被中断，提示与恢复冲突",
    "备机上跑的长报表老是被取消，是什么原因",
    "queries on the standby keep getting cancelled",
    "从库的查询报恢复冲突",
])
def test_recognizes_standby_queries_canceled_by_recovery(question):
    assert standby_cancel.relevant(question)


@pytest.mark.parametrize("question", [
    "从库同步一直跟不上，延迟还在涨，帮我看看原因和处理办法",
    "备库延迟很大，回放落后了 2G",
    "主库 CPU 打满了，查询都很慢",
    "我把一个跑了很久的查询取消了，现在库还是很慢",
    "备库上有个查询跑了很久，能不能 pg_terminate_backend 掉",
    "",
])
def test_other_questions_are_not_this_symptom(question):
    assert not standby_cancel.relevant(question)
    assert standby_cancel.tasks(Runner({}), question) == {}


def test_task_reads_settings_once_when_recognized():
    runner = Runner({standby_cancel.SCRIPT: SETTINGS})
    (name, call), = standby_cancel.tasks(runner, QUESTION).items()
    assert name == standby_cancel.SCRIPT == "config.settings"
    assert call().rows and runner.calls == [standby_cancel.SCRIPT]


# ---------------------------------------------------------------- 取值写法

@pytest.mark.parametrize("name, setting, unit, expect", [
    ("max_standby_streaming_delay", "3000", "ms", "3000ms（3 秒）"),
    ("max_standby_streaming_delay", "30000", "ms", "30000ms（30 秒）"),
    ("max_standby_archive_delay", "-1", "ms", "-1ms（%s）" % standby_cancel.WAIT_FOREVER),
    ("max_standby_streaming_delay", "0", "ms", "0ms（%s）" % standby_cancel.NO_WAIT),
    ("max_standby_streaming_delay", "500", "ms", "500ms"),
    ("hot_standby_feedback", "off", "", "off"),
    ("vacuum_defer_cleanup_age", "0", "", "0"),
])
def test_value_text_keeps_the_raw_value_and_explains_delays(name, setting, unit, expect):
    assert standby_cancel.value_text(name, {"setting": setting, "unit": unit}) == expect


# ---------------------------------------------------------------- 证据

def test_one_measured_item_lists_all_four_parameters():
    (item,) = standby_cancel.evidence(SETTINGS, "standby")
    assert (item["source"], item["metric"], item["category"]) == (
        standby_cancel.SOURCE, standby_cancel.METRIC, standby_cancel.CATEGORY)
    assert item["summary"] == (standby_cancel.LEAD + "hot_standby_feedback=off；max_standby_streaming_delay=3000ms（3 秒）；"
                               "max_standby_archive_delay=3000ms（3 秒）；vacuum_defer_cleanup_age=0")
    assert item["value"] == {"hot_standby_feedback": "off", "max_standby_streaming_delay": "3000",
                             "max_standby_archive_delay": "3000", "vacuum_defer_cleanup_age": "0"}
    assert item["objects"] == standby_cancel.PARAMS


def test_missing_parameter_and_primary_role_are_said_plainly():
    rows = [r for r in SETTINGS if r["name"] != "vacuum_defer_cleanup_age"]
    (item,) = standby_cancel.evidence(rows, "primary")
    assert standby_cancel.MISSING_NOTE % "vacuum_defer_cleanup_age" in item["summary"]
    assert standby_cancel.PRIMARY_NOTE in item["summary"]
    assert "vacuum_defer_cleanup_age" not in item["value"]


def test_no_parameter_found_gives_no_evidence():
    assert standby_cancel.evidence([{"name": "work_mem", "setting": "64MB"}]) == ()
    assert standby_cancel.evidence([]) == ()
    failed = SafeResult(script=standby_cancel.SCRIPT, ok=False, skipped_reason="timeout")
    assert standby_cancel.observe({standby_cancel.SCRIPT: failed}) == ()
    assert standby_cancel.observe({}) == ()


# ---------------------------------------------------------------- 接进首诊

def test_triage_records_parameters_without_candidate_or_new_stop_code(tmp_path):
    runner, result = _triage(tmp_path, {standby_cancel.SCRIPT: SETTINGS})
    assert runner.calls.count(standby_cancel.SCRIPT) == 1
    item = next(ev for ev in result.evidence if ev.source == standby_cancel.SOURCE)
    assert item.kind == "measured" and item.confirmed and "hot_standby_feedback=off" in item.summary
    assert all(item.id not in c["evidence_ids"] for c in result.candidate_causes)
    _, without = _triage(tmp_path, {})
    assert not any(ev.source == standby_cancel.SOURCE for ev in without.evidence)
    assert result.stop_decision.code == without.stop_decision.code
    assert [c["title"] for c in result.candidate_causes] == [c["title"] for c in without.candidate_causes]
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    assert out.count("- [%s] %s" % (item.id, item.summary)) == 1 and out.count(standby_cancel.NEXT_STEP) == 1
    assert len(out.encode("utf-8")) <= summary.stdout_budget(result)
    assert standby_cancel.NEXT_STEP not in summary.render_triage_stdout(without, "/tmp/ledger.json", session_handle="h")
    ledger = from_triage_pack(result, query_text=QUESTION)
    assert ledger.by_id()[item.id].source == standby_cancel.SOURCE


def test_summary_lines_list_the_item_once_and_say_counts_decide_the_kind():
    item = pack.TriageEvidence("E3", standby_cancel.SOURCE, "config", "参数")
    other = pack.TriageEvidence("E1", "triage.time_model", "time", "x")
    assert standby_cancel.summary_lines([other, item], []) == ["- [E3] 参数", standby_cancel.NEXT_STEP]
    assert standby_cancel.summary_lines([other, item], ["E3"]) == [standby_cancel.NEXT_STEP]
    assert standby_cancel.summary_lines([other], []) == []
    assert "分不出是快照冲突还是锁冲突" in standby_cancel.NEXT_STEP
    assert "按冲突类型拆开的库级冲突计数" in standby_cancel.NEXT_STEP and "missing" in standby_cancel.NEXT_STEP
    assert "confl_" not in standby_cancel.NEXT_STEP                 # 不写具体视图名、列名
    assert "先检索有没有现成条目能读，读不到就申请取数" in standby_cancel.NEXT_STEP


def test_missing_phrase_is_recognized_by_the_render_hold():
    """missing 照这句写「还差按冲突类型拆开的库级冲突计数」时,render 前的缺数拦截(common/wl/missing_hold)认得出
    点名的是哪份数据,能提示去申请;只写「冲突计数」(没有拆开的意思)认不出。"""
    from common.wl import missing_hold
    assert missing_hold.split_named_in("还差" + standby_cancel.MISSING_COUNTS)
    assert "missing 里写明还差" + standby_cancel.MISSING_COUNTS in standby_cancel.NEXT_STEP
    assert not missing_hold.split_named_in("还差冲突计数")


def test_other_question_reads_no_parameters(tmp_path):
    runner, result = _triage(tmp_path, {standby_cancel.SCRIPT: SETTINGS}, query="主库 CPU 打满了，查询都很慢",
                             role="primary")
    assert standby_cancel.SCRIPT not in runner.calls
    assert not any(ev.source == standby_cancel.SOURCE for ev in result.evidence)
