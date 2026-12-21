"""问 CPU 时首诊按 CPU 时间挑语句。

累计榜按总耗时排时，排第一的常是耗时大多花在数据 IO 上的大查询，定向查证若去查它，真正吃 CPU 的语句就进不了视野。
问 CPU 时：此刻在 CPU 上的会话归属优先；有窗口对比按窗口内 CPU 排，否则累计榜、占比和定向查证按 CPU 时间
(与 topsql.py --by cpu 同一排序表达式)；总耗时第一却主要耗在数据 IO 的语句另记一条对照证据。
"""
import json

import pytest

from common.evidence.ledger import from_triage_pack
from common.evidence.renderer import render_writing_brief
from common.evidence.schema import ActionItem
from common.evidence import action_policy
from common.evidence.submission import prepare_submission
from common.triage import cpu_rank, pack, running_sql, summary
from common.triage.candidates import action_candidates
from common.triage.sql_delta import analyze_sql_deltas
from test_triage_running_sql_units import _row  # noqa: E402

CPU_QUERY = "监控告警 CPU 使用率持续偏高，耗时最长的那条查询要不要先停掉？"
SLOW_QUERY = "业务都在变慢，帮我看看数据库怎么了"
REPORT = {"unique_sql_id": "3082736410", "calls": 177, "total_sec": 115418.0, "avg_ms": 652079.1,
          "cpu_sec": 8079.3, "io_sec": 107338.7,
          "query": "SELECT t.txn_id, t.amount, a.acct_name FROM acct.t_ledger_entry t JOIN acct.t_customer a ON a.acct_no = t.acct_no"}
HOT = {"unique_sql_id": "1409129564", "calls": 2685, "total_sec": 31000.5, "avg_ms": 11545.4,
       "cpu_sec": 30210.4, "io_sec": 512.0,
       "query": "SELECT prod_code, count(*) AS cnt FROM trade.t_cart GROUP BY prod_code"}
POINT = {"unique_sql_id": "2259604137", "calls": 3834095, "total_sec": 4945.98, "avg_ms": 1.29,
         "cpu_sec": 2837.23, "io_sec": 0.0, "query": "SELECT bal FROM acct.t_balance WHERE acct_no = $1"}
ROWS = [REPORT, HOT, POINT]
# 刚上线的高频小查询:累计榜上排不上,此刻在 CPU 上的会话却大多在跑它
FRESH_ID = "1137702461"
FRESH_SQL = "SELECT txn_id, txn_time, amount FROM acct.t_ledger_entry WHERE acct_no = $1 ORDER BY txn_time DESC LIMIT 10"
FRESH = [_row(200 + n, secs=0, status="none", event="none", sql_id=FRESH_ID, query=FRESH_SQL, user="lookup_user",
              app="lookup-app") for n in range(8)]
READERS = [_row(300 + n, secs=400, sql_id=REPORT["unique_sql_id"], query=REPORT["query"]) for n in range(6)]
REPORT_ON_CPU = [_row(310, secs=400, status="none", event="none", sql_id=REPORT["unique_sql_id"], query=REPORT["query"])]
SNAPSHOT = [*FRESH, *READERS, *REPORT_ON_CPU]


class Runner:
    """topsql.top_sql 按调用方给的排序参数返回;cpu 列缺失时模拟老白名单。会话采样每次都返回 snapshot。"""

    def __init__(self, rows=ROWS, *, cpu_ok=True, snapshot=SNAPSHOT):
        self.rows, self.cpu_ok, self.snapshot, self.calls = rows, cpu_ok, snapshot, []

    def run(self, name, values=None):
        self.calls.append((name, dict(values or {})))
        if name == "emergency.snapshot_capture":
            return list(self.snapshot)
        if name != cpu_rank.TOP_SQL_SCRIPT:
            return []
        order = (values or {}).get("order")
        if order == cpu_rank.CPU_ORDER:
            if not self.cpu_ok:
                raise RuntimeError('column "cpu_time" does not exist')
            return sorted(self.rows, key=lambda r: -r["cpu_sec"])
        rows = sorted(self.rows, key=lambda r: -r["total_sec"])
        return rows if self.cpu_ok else [{k: v for k, v in r.items() if k not in ("cpu_sec", "io_sec")} for r in rows]


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(running_sql, "SAMPLE_INTERVAL_S", 0.0)


def _triage(tmp_path, query=CPU_QUERY, **kw):
    runner = Runner(**kw)
    return runner, pack.collect_triage(runner, query_text=query, kb_dir=tmp_path / "missing", detail_dir=tmp_path)


@pytest.mark.parametrize("question, expected", [
    (CPU_QUERY, True), ("cpu 使用率 90% 了", True), ("处理器打满", True), ("会话都在排队等 CPU", True),
    ("数据盘读写打满了，谁在读写？", False), (SLOW_QUERY, False),
    ("CPU 不高但业务很慢", False), ("不是 CPU 的问题，查询越来越慢", False), ("CPU 使用率正常，连接数涨满了", False),
    ("内存与 CPU 都打满了", True), ("跟 CPU 无关，磁盘慢", False),
])
def test_cpu_questions(question, expected):
    assert cpu_rank.relevant(question) is expected


def test_the_cumulative_ranking_is_by_cpu_time(tmp_path):
    runner, result = _triage(tmp_path)
    assert (cpu_rank.TOP_SQL_SCRIPT, {"order": cpu_rank.CPU_ORDER, "limit": cpu_rank.TOP_LIMIT}) in runner.calls
    top = next(ev for ev in result.evidence if ev.source == "triage.top_sql")
    assert top.objects == (HOT["unique_sql_id"],) and top.metric == "sql_total_cpu_ms"
    assert top.summary.startswith("语句 1409129564 在榜内累计 CPU 时间 30210.4 秒，占榜内 CPU 时间 73.5%")
    assert "累计耗时 31000.5 秒（其中数据 IO 512.0 秒）" in top.summary


def test_sessions_on_cpu_name_the_statement_eating_cpu_now(tmp_path):
    runner, result = _triage(tmp_path)
    assert sum(name == "emergency.snapshot_capture" for name, _ in runner.calls) == cpu_rank.SAMPLES
    (item,) = [ev for ev in result.evidence if ev.source == cpu_rank.SESSION_SOURCE]
    assert item.objects[:3] == (FRESH_ID, "lookup-app", "lookup_user") and "acct.t_ledger_entry" in item.objects
    assert item.contribution_pct == item.value == 88.9
    assert item.summary.startswith("此刻 3 次会话采样里，在 CPU 上运行（没有等待事件）的前台会话共 27 个次，"
                                   "其中 24 个次（88.9%）在执行语句 1137702461（lookup-app / lookup_user）")
    (cause,) = result.candidate_causes
    assert (cause["candidate_id"], cause["title"], cause["primary_object"]) == (
        item.id, cpu_rank.CANDIDATE_TITLE, "SQL " + FRESH_ID)
    (branch,) = [b for b in result.dispatch_plan.branches if b.id == "B_SQL"]
    assert branch.args[-1] == FRESH_ID                   # 定向查证先查此刻吃 CPU 的语句,不是累计榜第一


def test_the_elapsed_leader_spent_on_io_is_recorded_for_contrast(tmp_path):
    _, result = _triage(tmp_path)
    (item,) = [ev for ev in result.evidence if ev.source == cpu_rank.CONTRAST_SOURCE]
    assert item.objects == () and item.value == 93.0
    assert item.summary == ("按累计耗时排第一的语句 3082736410 累计耗时 115418.0 秒，其中数据 IO 107338.7 秒、"
                            "CPU 8079.3 秒（分别占它自身累计耗时的 93.0% / 7.0%）；"
                            "此刻 3 次会话采样里它有 21 个次在执行，其中 18 个次在等磁盘读写；"
                            "在 CPU 上运行的前台会话共 27 个次，它占 3 个次（11.1%）：停掉它，此刻的 CPU 最多省下约这一份"
                            "（按会话采样计）；CPU 头号语句是 1137702461")
    (cause,) = result.candidate_causes
    assert item.id in cause["evidence_ids"]              # 对照随候选进写作素材,回答「停掉它行不行」要用


def test_the_cpu_candidate_offers_throttling_and_passes_the_gate(tmp_path):
    _, result = _triage(tmp_path)
    item = next(ev for ev in result.evidence if ev.source == cpu_rank.SESSION_SOURCE)
    choices = action_candidates(result)
    assert [c["candidate_id"] for c in choices] == ["A-%s-APP" % item.id, "A-%s-CHECK" % item.id]
    throttle, check = (ActionItem.from_dict(c["action"]) for c in choices)
    assert (throttle.priority, throttle.role, throttle.executor, throttle.approval, throttle.manual) == (
        "P0", "止血", "应用侧", "需要且待审批", True)
    assert throttle.text.startswith("请lookup-app 的负责人降低语句 1137702461 的调用频率")
    assert check.priority == "P2" and "1137702461 的执行计划" in check.text
    for action in (throttle, check):
        assert list(action_policy.field_errors(action)) == [], action.text
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    assert len(out.encode("utf-8")) <= summary.MAX_SUMMARY_BYTES
    sample = json.loads(out.rstrip("\n").split("\n")[-2])
    assert sample["actions"] == [{"root_cause_id": "RC1", "candidate_id": "A-%s-APP" % item.id}]
    ledger = from_triage_pack(result, query_text=CPU_QUERY)
    checked = prepare_submission(ledger, sample)
    assert checked.result.ok, checked.result.violations
    brief = render_writing_brief(ledger, checked)
    assert "分别占它自身累计耗时的 93.0% / 7.0%" in brief and "实施方式=由应用方经审批后人工执行" in brief


def test_too_few_sessions_on_cpu_give_no_attribution(tmp_path):
    runner, result = _triage(tmp_path, snapshot=[*FRESH[:1], *READERS])
    assert not any(ev.source == cpu_rank.SESSION_SOURCE for ev in result.evidence)
    (item,) = [ev for ev in result.evidence if ev.source == cpu_rank.CONTRAST_SOURCE]
    assert item.summary.endswith("CPU 头号语句是 1409129564")         # 没有会话归属时用按 CPU 排的累计榜第一


def test_other_questions_keep_the_elapsed_ranking(tmp_path):
    runner, result = _triage(tmp_path, query=SLOW_QUERY)
    assert all(values.get("order") != cpu_rank.CPU_ORDER for _, values in runner.calls)
    top = next(ev for ev in result.evidence if ev.source == "triage.top_sql")
    assert top.objects == (REPORT["unique_sql_id"],) and top.metric == "sql_total_ms"
    assert not any(ev.source == cpu_rank.CONTRAST_SOURCE for ev in result.evidence)
    # r2:「变慢」类问法也做会话归属,但只用首轮那一次采样(test_triage_slow_sessions_units.py)
    assert all("此刻 1 次会话采样里" in ev.summary for ev in result.evidence if ev.source == cpu_rank.SESSION_SOURCE)


def test_an_old_whitelist_without_cpu_time_falls_back_to_elapsed(tmp_path):
    _, result = _triage(tmp_path, cpu_ok=False)
    top = next(ev for ev in result.evidence if ev.source == "triage.top_sql")
    assert top.objects == (REPORT["unique_sql_id"],) and top.metric == "sql_total_ms"
    assert any("topsql.top_sql" in note for note in result.skipped_items)


def test_rows_without_cpu_columns_are_not_used_as_a_cpu_ranking():
    old = [{k: v for k, v in r.items() if k not in ("cpu_sec", "io_sec")} for r in ROWS]
    assert cpu_rank.complete(old) == ()
    assert cpu_rank.contrast(old, HOT["unique_sql_id"]) == ()


def test_no_contrast_when_the_elapsed_leader_is_also_the_cpu_leader_or_not_io_bound():
    assert cpu_rank.contrast([HOT, REPORT], HOT["unique_sql_id"]) == ()
    balanced = {**REPORT, "cpu_sec": 60000.0, "io_sec": 55418.0}
    assert cpu_rank.contrast([balanced, HOT], HOT["unique_sql_id"]) == ()


def test_cpu_ranking_shares_are_cpu_shares():
    items = analyze_sql_deltas((), (), sorted(ROWS, key=lambda r: -r["cpu_sec"]), by_cpu=True)
    assert [i.sql_id for i in items] == ["1409129564", "3082736410", "2259604137"]
    assert items[0].delta_share_pct == 73.5 and items[0].cpu_ms == 30210400.0 and items[0].io_ms == 512000.0
    assert "cpu_ms" in items[0].to_dict()
    assert "cpu_ms" not in analyze_sql_deltas((), (), ROWS)[0].to_dict()


def test_the_cpu_candidate_and_its_plan_branch_are_one_direction(tmp_path):
    _, result = _triage(tmp_path)
    assert result.compound.leads == ("SQL " + FRESH_ID,) and not result.compound.extended   # 对象已带方向前缀,不重复


def test_the_contrasted_statement_is_not_also_listed_as_off_limits(tmp_path):
    # 累计 CPU 也是那条大查询第一(它跑得久):累计榜那条证据挂着它的语句号,没被引用时会进禁提
    _, result = _triage(tmp_path, rows=[{**REPORT, "cpu_sec": 40000.0, "io_sec": 75418.0}, HOT, POINT])
    assert next(ev for ev in result.evidence if ev.source == "triage.top_sql").objects == (REPORT["unique_sql_id"],)
    item = next(ev for ev in result.evidence if ev.source == cpu_rank.SESSION_SOURCE)
    ledger = from_triage_pack(result, query_text=CPU_QUERY)
    judgment = {"status": "confirmed", "root_causes": [{"candidate_id": item.id}],
                "actions": [{"root_cause_id": "RC1", "candidate_id": "A-%s-APP" % item.id}]}
    brief = render_writing_brief(ledger, prepare_submission(ledger, judgment))
    banned = brief.split("### 正文禁提")[1].split("###")[0]
    assert "3082736410" in brief.split("### 正文禁提")[0] and "3082736410" not in banned


def _compare(sid, *, cur_ms, base_ms, cpu_ms, io_ms, calls=100):
    return {"sql_id": sid, "cur_calls": calls, "cur_db_ms": cur_ms, "base_calls": calls, "base_db_ms": base_ms,
            "cur_cpu_ms": cpu_ms, "cur_io_ms": io_ms, "query_sample": "select %s" % sid}


def test_with_a_window_comparison_a_cpu_question_ranks_by_cpu_inside_the_window():
    """有快照对的窗口对比时,问 CPU 按窗口内 CPU 排:窗口增量最大的是读盘大户,窗口内 CPU 最多的是另一条。"""
    rows = [_compare("4100000001", cur_ms=900000.0, base_ms=100000.0, cpu_ms=40000.0, io_ms=820000.0),
            _compare("4100000002", cur_ms=400000.0, base_ms=150000.0, cpu_ms=380000.0, io_ms=5000.0),
            _compare("4100000003", cur_ms=50000.0, base_ms=50000.0, cpu_ms=None, io_ms=None)]
    by_cpu = analyze_sql_deltas(rows, (), (), by_cpu=True)
    assert [i.sql_id for i in by_cpu] == ["4100000002", "4100000001", "4100000003"]   # 没有窗口内 CPU 的排最后
    assert (by_cpu[0].cpu_ms, by_cpu[0].io_ms) == (380000.0, 5000.0) and by_cpu[2].cpu_ms is None
    elapsed = analyze_sql_deltas(rows, (), ())
    assert [i.sql_id for i in elapsed][:2] == ["4100000001", "4100000002"] and elapsed[0].cpu_ms is None
    assert pack._window_cpu_text(by_cpu[0]) == "；故障窗口内 CPU 380000.0 ms（数据 IO 5000.0 ms）"
    assert pack._window_cpu_text(elapsed[0]) == ""


def test_contrast_gives_the_statements_share_of_sessions_on_cpu():
    """被排除的头号语句:给出它在「在 CPU 上的前台会话个次」里的份额,停掉它最多省下约这一份(r2)。"""
    series = [SNAPSHOT, SNAPSHOT]
    (fields,) = cpu_rank.contrast(ROWS, HOT["unique_sql_id"], series)
    on_cpu = [r for rows in series for r in cpu_rank._on_cpu(rows)]
    mine = sum(cpu_rank._sid(r) == REPORT["unique_sql_id"] for r in on_cpu)
    assert mine == 2 and len(on_cpu) > mine
    assert ("在 CPU 上运行的前台会话共 %d 个次，它占 2 个次（%.1f%%）：停掉它，此刻的 CPU 最多省下约这一份"
            % (len(on_cpu), 200.0 / len(on_cpu))) in fields["summary"]
    assert "在 CPU 上运行的前台会话" not in cpu_rank.contrast(ROWS, HOT["unique_sql_id"], [[]])[0]["summary"]
