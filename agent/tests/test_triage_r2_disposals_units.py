"""首诊 r2 补的几类处置:统计失真的止血、提交等同步备的止血、长语句与运行态计划的读法(1.6.1-r2)。

机制:
  · 统计失真:读这张表的长语句挂到 READERS_MAX 条;另给 P0 止血「确认可中断后由人工取消这些长语句、统计收集完再重跑」,
    收集统计信息那一项的正文指向它;这些长语句自己的取消项,理由与重跑条件按统计失真写,不再写改成分批;
  · 提交等同步备:除复查外给一项需审批的止血(运维确认同步备故障后临时不再等它),风险写明降级期间可能丢事务、
    恢复后要改回,并明确不要结束停在提交上的会话;复制分段并列时补一句分段的读法;
  · 长语句摘要给等待事件补白话;运行态计划里有排序 / 哈希节点时按 rows × width 估算并与 work_mem 对照;
    只读语句的取消复查补「临时文件随语句结束释放」;plan-branch --pid 补涉及表的当前页数与目录估算行数。
所有处置都过 action_policy.field_errors。
"""
import json

import pytest

from common import guc_policy
from common.evidence import EvidenceItem, EvidenceLedger, load_ledger, save_ledger
from common.evidence import action_policy
from common.evidence.ledger import from_triage_pack
from common.evidence.schema import ActionItem
from common.evidence.submission import prepare_submission
from common.triage import pack, replication, running_sql, runtime_plan, session_mix, stats_skew, summary
from common.triage.candidates import action_candidates, candidate_causes
from test_triage_running_sql_units import _row  # noqa: E402

STATS_Q = "上线新版本以后报表一直跑不完，明显变慢了，要不要回滚？"
STUCK = "柜面业务从十几分钟前开始大面积卡住，应用一直在报超时，帮我查一下原因"
TABLE = "s2.t_big"


class Runner:
    def __init__(self, scripts=None, snapshot=()):
        self.scripts, self.snapshot, self.calls = dict(scripts or {}), list(snapshot), []

    def run(self, name, values=None):
        self.calls.append((name, dict(values or {})))
        if name == "emergency.snapshot_capture":
            return list(self.snapshot)
        return list(self.scripts.get(name, ()))


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(running_sql, "SAMPLE_INTERVAL_S", 0.0)


def _ok(choices):
    for choice in choices:
        assert list(action_policy.field_errors(ActionItem.from_dict(choice["action"]))) == [], choice
    return [ActionItem.from_dict(c["action"]) for c in choices]


def _of(result, cid):
    return [c for c in action_candidates(result) if c["cause_candidate_id"] == cid]


# ---------------------------------------------------------------- 统计失真

def _stat():
    return {"tbl_name": TABLE, "frozen_pages": 30000, "cur_pages": 90000, "frozen_tuples": 0, "live_tuples": 3000000,
            "stat_columns": 5, "last_analyze": "never", "last_autoanalyze": "never"}


def _reader(pid, sid):
    return _row(pid, secs=900, sql_id=sid, event="DataFileRead",
                query="SELECT k, sum(v) FROM %s WHERE grp = $1 GROUP BY k" % TABLE)


def _stats_triage(tmp_path, readers=2):
    snapshot = [_reader(500 + n, str(9100 + n)) for n in range(readers)]
    runner = Runner({stats_skew.SCRIPT: [_stat()]}, snapshot)
    return pack.collect_triage(runner, query_text=STATS_Q, kb_dir=tmp_path / "missing", detail_dir=tmp_path)


def test_stats_candidate_gets_a_p0_cancel_of_the_readers(tmp_path):
    result = _stats_triage(tmp_path)
    item = next(ev for ev in result.evidence if ev.source == stats_skew.SOURCE)
    readers = [ev for ev in result.evidence if ev.source == running_sql.SOURCE]
    cause = next(c for c in result.candidate_causes if c["candidate_id"] == item.id)
    assert {r.id for r in readers} <= set(cause["evidence_ids"])
    choices = _of(result, item.id)
    assert [c["candidate_id"] for c in choices] == ["A-%s-STATS" % item.id, "A-%s-APP" % item.id]
    fix, cancel = _ok(choices)
    assert "见同一根因下的止血项" in fix.text and "另行处理" not in fix.text
    assert (cancel.priority, cancel.role, cancel.kind, cancel.executor, cancel.approval) == (
        "P0", "止血", "应用侧处理", "应用侧", "需要且待审批")
    assert cancel.target == "pid=500、pid=501"
    assert cancel.text == ("先确认这些执行可以中断，再由人工（DBA 或应用侧）取消会话 pid=500、会话 pid=501"
                           "（应用 stats-app 仍在读 %s 的长语句）；"
                           "统计信息收集完成后再重跑，只有新开始的语句才会用新计划。" % TABLE)


def test_the_default_template_ends_up_with_both_the_fix_and_the_cancel(tmp_path):
    result = _stats_triage(tmp_path)
    item = next(ev for ev in result.evidence if ev.source == stats_skew.SOURCE)
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    sample = json.loads(out.rstrip("\n").split("\n")[-2])
    checked = prepare_submission(from_triage_pack(result, query_text=STATS_Q), sample)
    assert checked.result.ok, checked.result.violations
    chosen = {a.candidate_id for a in checked.judgment.actions}
    assert {"A-%s-STATS" % item.id, "A-%s-APP" % item.id} <= chosen


def test_readers_of_a_skewed_table_are_cancelled_for_the_stats_reason(tmp_path):
    result = _stats_triage(tmp_path, readers=1)
    reader = next(ev for ev in result.evidence if ev.source == running_sql.SOURCE)
    (cancel, *rest) = _ok(_of(result, reader.id))
    assert "统计信息与实际严重不符" in cancel.text and TABLE in cancel.text
    assert "等 %s 的统计信息收集完成后再重跑" % TABLE in cancel.risk_reason and "分批" not in cancel.risk_reason
    assert "临时文件" not in cancel.verify, "v1.7.8:没有落盘读数的只读语句不写临时文件释放"
    assert all(a.kind != "改语句" for a in rest)


def _item(eid, source, summary, objects, metric="m"):
    return EvidenceItem(eid, source, summary, category="sql", metric=metric, objects=objects)


def test_up_to_five_readers_are_attached():
    items = [_item("E1", stats_skew.SOURCE, "表 %s 的统计信息里记的是 0 行" % TABLE, (TABLE,), stats_skew.METRIC)]
    items += [_item("E%d" % (n + 2), running_sql.SOURCE, "会话 pid=%d 的语句已执行 900 秒仍未结束" % (700 + n),
                    (str(700 + n), str(800 + n), TABLE), running_sql.METRIC) for n in range(7)]
    cause = next(c for c in candidate_causes(items, query_text=STATS_Q) if c["candidate_id"] == "E1")
    assert cause["evidence_ids"] == ["E1", "E2", "E3", "E4", "E5", "E6"] == ["E1"] + [
        "E%d" % (n + 2) for n in range(stats_skew.READERS_MAX)]


def test_a_reader_with_a_sort_plan_gets_no_batching_rewrite():
    plan = ("会话 pid=700 此刻的运行态计划（gs_get_explain 取内核里正在执行的计划，未执行该语句；行数为估算）："
            "Sort  (rows=900 width=10)\n  Sort Key: k\n  ->  Seq Scan on t_big  (rows=900 width=10)")
    items = (_item("E1", stats_skew.SOURCE, "表 %s 的统计信息里记的是 0 行" % TABLE, (TABLE,), stats_skew.METRIC),
             _item("E2", running_sql.SOURCE, "会话 pid=700 的语句已执行 900 秒仍未结束，语句 SELECT k FROM %s" % TABLE,
                   ("700", "800", TABLE), running_sql.METRIC),
             _item("E3", runtime_plan.PLAN_SOURCE, plan, ("700", "800", TABLE), runtime_plan.PLAN_METRIC))
    ledger = EvidenceLedger("t", "k", "env", items=items, query_text=STATS_Q)
    assert [c["candidate_id"][-3:] for c in _of(ledger, "E2")] == ["APP", "ECK"]
    without = EvidenceLedger("t", "k", "env", items=items[1:], query_text=STATS_Q)
    assert [c["candidate_id"][-3:] for c in _of(without, "E2")] == ["APP", "ECK", "SQL"]


# ---------------------------------------------------------------- 提交等同步备

def _commit_rows():
    return [_row(1000 + n, secs=0, status="wait wal sync", event="none", sql_id="777", query="COMMIT", app="app-w")
            for n in range(15)]


LAG_ROW = {"application_name": "standby_y", "client_addr": "10.9.0.3", "state": "Streaming", "sync_state": "Sync",
           "lag_bytes": 300 << 20, "send_lag_bytes": 0, "write_lag_bytes": 1 << 20, "flush_lag_bytes": 0,
           "replay_lag_bytes": 299 << 20}


def _commit_ledger(setting="on", lag=True):
    fields = [*session_mix.commit_evidence(_commit_rows(), setting), *session_mix.wait_mix(_commit_rows()),
              *(replication.lag_evidence([LAG_ROW]) if lag else ())]
    items = tuple(EvidenceItem("E%d" % (i + 1), f["source"], f["summary"], category=f.get("category", ""),
                               metric=f.get("metric", ""), value=f.get("value"),
                               contribution_pct=f.get("contribution_pct"), objects=tuple(f.get("objects", ())))
                  for i, f in enumerate(fields))
    return EvidenceLedger("t", "k", "env", items=items, query_text=STUCK)


def test_commit_wait_gets_an_approved_relief_with_its_risks():
    ledger = _commit_ledger()
    choices = _of(ledger, "E1")
    assert [c["candidate_id"] for c in choices] == ["A-E1-CHECK", "A-E1-GUC"]
    check, relief = _ok(choices)
    assert check.text.endswith(session_mix.COMMIT_SEGMENT_NOTE) and session_mix.COMMIT_DONT in check.risk_reason
    assert (relief.kind, relief.priority, relief.role, relief.executor, relief.approval, relief.target) == (
        "调参数", "P0", "止血", "DBA", "需要且待审批", "synchronous_commit")
    assert "运维确认同步备故障后，经变更审批，临时让主库提交不再等这台同步备" in relief.text
    assert "可能丢失" in relief.risk_reason and "要改回" in relief.risk_reason
    assert "不要结束或取消停在提交上的会话" in relief.risk_reason and "重复执行" in relief.risk_reason
    for act in (check, relief):
        assert not any(word in "".join((act.text, act.verify, act.risk_reason)).lower()
                       for word in ("alter system", "gs_guc"))
    assert action_policy.text_operations(relief.text) <= {"调参数"}
    assert guc_policy.violations(relief.text) == []


def test_the_relief_passes_the_gate():
    ledger = _commit_ledger()
    judgment = {"status": "confirmed", "root_causes": [{"candidate_id": "E1"}],
                "actions": [{"root_cause_id": "RC1", "candidate_id": "A-E1-GUC"},
                            {"root_cause_id": "RC1", "candidate_id": "A-E1-CHECK"}]}
    checked = prepare_submission(ledger, judgment)
    assert checked.result.ok, checked.result.violations
    assert {a.candidate_id for a in checked.judgment.actions} == {"A-E1-GUC", "A-E1-CHECK"}


def test_no_relief_without_the_measured_commit_setting_and_no_note_without_lag():
    choices = _of(_commit_ledger(setting="", lag=False), "E1")
    assert [c["candidate_id"] for c in choices] == ["A-E1-CHECK"]
    assert choices[0]["action"]["text"] == session_mix.COMMIT_CHECK


# ---------------------------------------------------------------- 长语句与运行态计划

def test_running_summary_explains_the_wait_events():
    rows = [[_row(9, secs=900, event=e, sql_id="5", query="SELECT * FROM s3.t_h ORDER BY k")]
            for e in ("BufFileRead", "BufFileWrite", "DataFileRead")]
    rest = iter(rows[1:])
    (item,) = running_sql.observe(rows[0], lambda: next(rest, None), deadline=float("inf"))
    assert "BufFileRead 1 次、BufFileWrite 1 次、DataFileRead 1 次" in item["summary"]
    assert ("BufFileRead、BufFileWrite 是读写临时文件（排序 / 哈希落盘），DataFileRead 是读数据文件"
            in item["summary"])


SORT_PLAN = ["Sort  (cost=10.00..20.00 rows=50000000 width=200)", "  Sort Key: k",
             "  ->  Seq Scan on t_h  (cost=0.00..10.00 rows=50000000 width=200)"]


@pytest.mark.parametrize("plan, work_mem, expected", [
    (SORT_PLAN, "64MB", "排序量约 50000000 行 × 200 字节 ≈ 9.3 GB，远超当前 work_mem（64 MB，取自环境档案参数），"
                        "排序段会写临时文件（按计划估算，不是实测）；库级临时文件计数要等语句结束才计入，此刻看不到"),
    (SORT_PLAN, "4GB", "排序量约 50000000 行 × 200 字节 ≈ 9.3 GB，超过当前 work_mem（4096 MB，取自环境档案参数），"
                       "排序段会写临时文件（按计划估算，不是实测）；库级临时文件计数要等语句结束才计入，此刻看不到"),
    (SORT_PLAN, "", "排序量约 50000000 行 × 200 字节 ≈ 9.3 GB，超过 work_mem 的部分会写临时文件（按计划估算，不是实测）；"
                    "库级临时文件计数要等语句结束才计入，此刻看不到"),
    (["Hash Join  (cost=1..2 rows=10 width=8)", "  ->  Hash  (cost=1..2 rows=1000 width=100)"], "65536",
     "哈希量约 1000 行 × 100 字节 ≈ 1 MB，在当前 work_mem（64 MB，取自环境档案参数）以内（按计划估算，不是实测）"),
    (["Index Scan using pk on t_h  (cost=1..2 rows=1 width=8)", "  Sort Key: k"], "64MB", ""),
])
def test_spill_estimate(plan, work_mem, expected):
    assert runtime_plan.spill_estimate("\n".join(plan), work_mem) == expected


class PlanRunner:
    def __init__(self, plan, tables=()):
        self.rows = {"explain.kernel_funcs": [{"item": "version", "detail": "GaussDB Kernel 505.2.1"},
                                              {"item": "func:gs_get_explain", "detail": "bigint"}],
                     "explain.runtime_plan": [{"gs_get_explain": line} for line in plan],
                     "explain.session_by_pid": [{"pid": "321", "query": "SELECT * FROM s3.t_h ORDER BY k"}],
                     runtime_plan.TABLES_SCRIPT: list(tables)}
        self.calls = []

    def run(self, name, values=None):
        self.calls.append((name, values))
        return list(self.rows.get(name, []))


def test_runtime_plan_carries_the_estimate_with_work_mem():
    fields = runtime_plan.runtime_plan(PlanRunner(SORT_PLAN), ("321", "5", "s3.t_h"), [], "64MB")
    assert fields["summary"].endswith("远超当前 work_mem（64 MB，取自环境档案参数），排序段会写临时文件（按计划估算，不是实测）；"
                                      "库级临时文件计数要等语句结束才计入，此刻看不到")
    plans = runtime_plan.runtime_plans(PlanRunner(SORT_PLAN), [{"objects": ("321", "5", "s3.t_h")}],
                                       deadline=float("inf"), skipped=[], work_mem="64MB")
    assert plans[0]["summary"] == fields["summary"]


def test_plan_branch_pid_adds_pages_and_catalog_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    path = str(save_ledger(EvidenceLedger("t", "k", "env")))
    tables = [{"nspname": "s3", "relname": "t_h", "relpages": "800.0", "reltuples": "40000", "curpages": "92000.0",
               "relkind": "r", "size_mb": "718.8"}]
    runner = PlanRunner(SORT_PLAN, tables)
    out = runtime_plan.record(runner, path, load_ledger(path), 321, "64MB")
    assert out.endswith("。s3.t_h 当前 92000 页，目录估算 40000 行") and "远超当前 work_mem" in out
    assert (runtime_plan.TABLES_SCRIPT, {"names": "'t_h'"}) in runner.calls
    assert load_ledger(path).items[-1].summary.endswith("当前 92000 页，目录估算 40000 行")


def test_only_read_only_cancels_mention_temp_files_and_rewrite_keeps_work_mem_to_the_session():
    def item(query):
        return EvidenceItem("E1", running_sql.SOURCE, "会话 pid=9（app-r）的语句已执行 900 秒，等待 BufFileWrite 3 次，语句 " + query,
                            objects=("9", "5"))
    assert "临时文件随即释放" in running_sql.cancel_verify(item("SELECT * FROM s3.t_h ORDER BY k"))
    assert running_sql.cancel_verify(item("UPDATE s3.t_h SET v = 1")) == running_sql.CANCEL_VERIFY
    assert "只在该会话上调大 work_mem，不改实例级参数" in running_sql.REWRITE_RISK
    assert guc_policy.violations(running_sql.REWRITE_RISK) == []
