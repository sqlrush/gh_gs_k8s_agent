"""首诊列出「此刻还在执行、已跑很久、主要在等磁盘读写」的业务语句。

一条临时导出整体排序、排序段写满临时文件,磁盘被它打满;用户问「谁在读写」时首诊原先停在
STOP_EVIDENCE_INSUFFICIENT —— 候选根因只认阻塞链、执行计划和窗口增量,还在跑的语句不在 Top SQL 里。
现在首轮会话采样里已执行超过长语句门槛、不在等锁的前台业务语句会被跟采,多数采样在等磁盘读写的列为候选根因,
带 pid、语句编号、已执行时长和等待分布;短查询、空闲会话、后台线程、等锁会话、GRMP 与平台账号的查询不列,
所问现象点名别的资源(CPU、连接、锁……)时也不列。
三次里磁盘读写没过半、补采仍可能过半的(一次读盘两次在算),补采到五次再按过半判:约一成时间在算的导出语句,
只采三次约有 4% 的首诊会漏掉它。
"""
import importlib.util
import io
import json
import pathlib
import re
import sys

import pytest

from common.evidence import action_policy
from common.evidence.schema import ActionItem
from common.triage import cpu_rank, pack, running_sql, session_mix, summary
from common.triage.candidates import action_candidates, candidate_causes

AGENT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = AGENT / "skills/gaussdb-diagnose/scripts/diagnose.py"
HEALTH_THRESHOLDS = AGENT / "skills/gaussdb-health/scripts/thresholds.py"
IO_QUERY = "数据盘 IO 使用率一直 100%，应用响应都慢了，是哪些会话在读写？"
CPU_QUERY = "监控告警 CPU 使用率持续偏高，耗时最长的那条查询要不要先停掉？"
PID, SID = "140221993870965", "2795061432"
EXPORT_SQL = ("SELECT transfer_id, from_acct, to_acct, amount, trans_time, channel, remark FROM trade.t_remit "
              "WHERE trans_time >= '2026-06-01' AND trans_time < '2026-12-01' ORDER BY to_acct, trans_time")


def _row(pid, *, secs, status="wait io", event="BufFileRead", sql_id="0", query="select 1", state="active",
         client=1, user="stats_user", app="stats-app", block="0", sessionid=None):
    return {"pid": str(pid), "sessionid": str(sessionid or pid), "client_connection": str(client), "datname": "coredb",
            "usename": user, "app_name": app, "client_ip": "10.8.1.7", "state": state, "wait_status": status,
            "wait_event": event, "lockmode": "", "block_sessionid": str(block), "xact_sec": str(secs),
            "query_sec": str(secs), "unique_sql_id": str(sql_id), "query_sample": query[:160]}


def _export(secs, status="wait io", event="BufFileRead"):
    return _row(PID, secs=secs, status=status, event=event, sql_id=SID, query=EXPORT_SQL)


def _cpu(row):
    return {**row, "wait_status": "none", "wait_event": "none"}


NOISE = [
    _row(11, secs=3, sql_id="1745501873", query="SELECT order_id FROM trade.t_cart WHERE cust_id = $1"),  # 短查询
    _row(12, secs=900, state="idle in transaction", status="none", event="none", sql_id="5",
         query="UPDATE acct.t_customer SET bal = bal - 1 WHERE acct_no = $1"),                            # 事务内空闲
    _row(13, secs=1189, client=0, user="rdsAdmin", app="AutoVacWorker",
         query="autovacuum: VACUUM trade.t_cart", event="DataFileRead"),                                # 后台线程
    _row(14, secs=1800, status="acquire lock", event="relation", block="99", sql_id="2054712608",
         query="UPDATE trade.t_cart SET status = $1 WHERE order_id = $2"),                             # 等锁
    _row(15, secs=420, user="dbmon_agent", app="PostgreSQL JDBC Driver", sql_id="0",
         query="SELECT a.pid, a.sessionid FROM pg_stat_activity a LEFT JOIN pg_thread_wait_status w "
               "ON w.sessionid = a.sessionid"),                                                         # 中间件的诊断查询
    _row(16, secs=700, user="rdsAdmin", app="cm_agent", sql_id="7",
         query="SELECT count(*) FROM trade.t_cart"),                                                   # 平台账号
]


class Runner:
    """emergency.snapshot_capture 按调用顺序依次返回各次采样(用完后重复最后一次)。"""

    def __init__(self, samples, rows=None):
        self.samples, self.rows, self.calls = list(samples), dict(rows or {}), []

    def run(self, name, _values=None):
        self.calls.append(name)
        if name == "emergency.snapshot_capture":
            n = sum(c == name for c in self.calls) - 1
            return self.samples[min(n, len(self.samples) - 1)]
        return self.rows.get(name, [])


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(running_sql, "SAMPLE_INTERVAL_S", 0.0)


def _observe(series, **kw):
    rest = iter(series[1:])
    return running_sql.observe(series[0], lambda: next(rest, None), deadline=float("inf"), **kw)


def test_long_statement_threshold_is_the_health_running_sql_notice():
    spec = importlib.util.spec_from_file_location("health_thresholds_for_triage", HEALTH_THRESHOLDS)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod                     # dataclass 要按模块名找到自己
    spec.loader.exec_module(mod)
    assert running_sql.RUNNING_SQL_NOTICE_S == mod.Thresholds().running_sql_notice


def test_only_long_foreground_business_statements_not_waiting_on_locks_are_followed():
    floor = running_sql.RUNNING_SQL_NOTICE_S
    rows = [*NOISE, _export(622), _row(17, secs=floor - 1, sql_id="8", query="SELECT * FROM acct.t_ledger_entry")]
    assert [r["pid"] for r in running_sql.long_running(rows)] == [PID]
    edge = _row(18, secs=floor, sql_id="9", query="SELECT * FROM acct.t_ledger_entry")
    assert [r["pid"] for r in running_sql.long_running([edge])] == ["18"]      # 恰好到门槛算
    assert running_sql.long_running([{**edge, "query_sec": "n/a"}]) == []         # 时长取不出的不当 0 秒、也不列


def test_io_majority_over_samples_gives_pid_sql_elapsed_and_waits():
    items = _observe([[*NOISE, _export(622)], [_export(623, event="BufFileWrite")], [_cpu(_export(624))]])
    assert len(items) == 1
    item = items[0]
    assert item["metric"] == running_sql.METRIC and item["value"] == 624
    assert item["objects"][:3] == (PID, SID, "trade.t_remit")
    text = item["summary"]
    for part in ("pid=" + PID, "stats-app，stats_user", SID, "已执行 624 秒仍未结束", "长语句门槛 300 秒",
                 "3 次采样中 2 次在等待磁盘读写", "BufFileRead 1 次", "BufFileWrite 1 次", "CPU 1 次", "trade.t_remit"):
        assert part in text, part
    assert not re.search(r"\b(?:mock|scenario|test|demo)\b|剧本|题号|故障", text, re.I)


@pytest.mark.parametrize("later", [
    [[_cpu(_export(623))], [_cpu(_export(624))], [_cpu(_export(625))]],   # 四次里只有一次在等 IO:主要在算
    [[_export(623)], []],                                         # 第三次采样时已经结束:不是「此刻还在执行」
    [[_export(623)], [_export(2)]],                               # 同一会话换了一条新语句(已执行秒数归零)
    [[_export(623)], [{**_export(624), "sessionid": "1"}]],       # 会话号复用
])
def test_mostly_not_io_finished_or_restarted_statements_are_not_listed(later):
    assert _observe([[_export(622)], *later]) == ()


def _counted(series):
    """按顺序返回各次补采,记下补采了几次(首轮那次不算)。"""
    rest, calls = iter(series[1:]), []

    def resample():
        calls.append(1)
        return next(rest, None)
    return series[0], resample, calls


def test_one_io_in_three_samples_twice_more_and_lists_it_when_io_is_the_majority_of_five():
    first, resample, calls = _counted([[*NOISE, _export(622)], [_cpu(_export(623))], [_cpu(_export(624))],
                                       [_export(625, event="BufFileWrite")], [_export(626, event="DataFileRead")],
                                       [_export(627)]])
    (item,) = running_sql.observe(first, resample, deadline=float("inf"))
    assert len(calls) == running_sql.SAMPLES_MAX - 1 == 4             # 第六次不再采
    text = item["summary"]
    for part in ("已执行 626 秒仍未结束", "5 次采样中 3 次在等待磁盘读写", "CPU 2 次", "BufFileRead 1 次",
                 "BufFileWrite 1 次", "DataFileRead 1 次"):
        assert part in text, part


@pytest.mark.parametrize("waits,taken", [
    (["io", "cpu", "cpu", "cpu", "io"], 4),     # 第四次又在算:再采也过不了半,不再采
    (["io", "cpu", "cpu", "io", "cpu"], 5),     # 五次里两次读盘
    (["cpu", "cpu", "cpu", "io", "io"], 3),     # 三次都在算:补采也过不了半,不补采
    (["cpu", "io", "cpu", "io", "io"], 5),     # 补采到五次过半的才列(这一例列)
])
def test_extra_samples_only_while_the_io_majority_is_still_reachable(waits, taken):
    rows = [_export(622 + i) if w == "io" else _cpu(_export(622 + i)) for i, w in enumerate(waits)]
    first, resample, calls = _counted([[row] for row in rows])
    items = running_sql.observe(first, resample, deadline=float("inf"))
    assert len(calls) == taken - 1
    listed = waits[:taken].count("io") * 2 > taken
    assert len(items) == listed
    if listed:
        assert "%d 次采样中 %d 次在等待磁盘读写" % (taken, waits[:taken].count("io")) in items[0]["summary"]


def test_a_statement_already_settled_is_judged_on_its_own_samples():
    other = "1517734209"

    def mixed(secs, kind):
        row = _row(300, secs=secs + 100, sql_id=other, event="DataFileRead", query="SELECT * FROM acct.t_ledger_entry")
        return row if kind == "io" else _cpu(row)
    series = [[_export(622), mixed(622, "io")], [_export(623, event="BufFileWrite"), _cpu(mixed(623, "cpu"))],
              [_cpu(_export(624)), _cpu(mixed(624, "cpu"))], [_cpu(_export(625)), mixed(625, "io")],
              [_cpu(_export(626)), mixed(626, "io")]]
    first, resample, calls = _counted(series)
    items = running_sql.observe(first, resample, deadline=float("inf"))
    assert len(calls) == 4                                            # 为第二条语句补采到五次
    by_sql = {item["objects"][1]: item["summary"] for item in items}
    assert "3 次采样中 2 次在等待磁盘读写" in by_sql[SID]              # 前三次已过半,之后的补采不算它的
    assert "5 次采样中 3 次在等待磁盘读写" in by_sql[other]


def test_extra_samples_stop_at_the_triage_deadline():
    now = [0.0]

    def sleep(gap):
        now[0] += gap
    first, resample, calls = _counted([[_export(622)], [_cpu(_export(623))], [_cpu(_export(624))],
                                       [_export(625)], [_export(626)]])
    items = running_sql.observe(first, resample, deadline=2.5, interval_s=1.0, clock=lambda: now[0], sleep=sleep)
    assert len(calls) == 2 and items == ()                            # 时限只够采三次:按三次判,一次读盘不过半


def test_samples_stop_at_the_triage_deadline_and_the_count_is_stated():
    calls = []
    items = running_sql.observe([_export(622)], lambda: calls.append(1) or [_export(623)], deadline=0.0,
                                clock=lambda: 0.0)
    assert calls == [] and "1 次采样中 1 次在等待磁盘读写" in items[0]["summary"]
    failed = running_sql.observe([_export(622)], lambda: None, deadline=float("inf"))   # 跟采失败:按已有的一次判断
    assert "1 次采样中 1 次" in failed[0]["summary"]


def test_sessions_running_the_same_statement_are_merged_and_items_are_capped():
    same = [_row(100 + i, secs=650 - i, sql_id="3082736410", event="DataFileRead",
                 query="SELECT t.txn_id FROM acct.t_ledger_entry t WHERE t.branch_no = $1") for i in range(4)]
    others = [_row(200 + i, secs=500, sql_id=str(900 + i), query="SELECT * FROM acct.t_ledger_entry") for i in range(5)]
    items = _observe([same + others])
    assert len(items) == running_sql.MAX_ITEMS
    assert items[0]["objects"][:2] == ("100", "3082736410") and "另有 3 个会话在执行同一语句" in items[0]["summary"]


@pytest.mark.parametrize("question,expected", [
    (IO_QUERY, True), ("库很慢，接口都超时了，是什么原因？", True), ("CPU 高，磁盘 IO 也很高", True),
    (CPU_QUERY, False), ("连接数一路往上涨，应用拿不到连接", False), ("ALTER TABLE 把 trade.t_cart 堵住了", False),
    ("备库延迟越来越大", False), ("自动清理好像没在干活，死元组一直很多", False),
])
def test_only_io_or_unspecified_symptoms_consider_long_io_statements(question, expected):
    assert running_sql.relevant(question) is expected


def _triage(tmp_path, samples, query=IO_QUERY):
    runner = Runner(samples)
    result = pack.collect_triage(runner, query_text=query, kb_dir=tmp_path / "missing", detail_dir=tmp_path)
    return runner, result


def test_triage_lists_the_export_as_a_candidate_with_a_check_action(tmp_path):
    runner, result = _triage(tmp_path, [[*NOISE, _export(622)], [_export(623)], [_export(624, event="BufFileWrite")]])
    assert runner.calls.count("emergency.snapshot_capture") == running_sql.SAMPLES
    item = next(ev for ev in result.evidence if ev.source == running_sql.SOURCE)
    # 排在原有证据之后,原编号不变(r2 的会话构成证据再排在它后面)
    assert [ev.id for ev in result.evidence if ev.source not in session_mix.SOURCES][-1] == item.id
    (cause,) = result.candidate_causes
    assert (cause["candidate_id"], cause["title"], cause["primary_object"]) == (
        item.id, running_sql.CANDIDATE_TITLE, "pid=" + PID)
    assert result.stop_decision.code != "STOP_EVIDENCE_INSUFFICIENT"
    # 止血(P0,取消该语句,需人工执行)在前,此刻计划的复查(P2)在后;没取到运行态计划时不给改写
    cancel, check = action_candidates(result)
    assert [cancel["candidate_id"], check["candidate_id"]] == ["A-%s-APP" % item.id, "A-%s-CHECK" % item.id]
    action = ActionItem.from_dict(check["action"])
    assert action.priority == "P2" and action.target == "pid=" + PID
    assert list(action_policy.field_errors(action)) == []
    out = summary.render_triage_stdout(result, "/tmp/ledger.json")
    assert "候选 %s %s" % (item.id, running_sql.CANDIDATE_TITLE) in out and SID in out and "已执行 624 秒" in out
    assert len(out.encode("utf-8")) <= summary.MAX_SUMMARY_BYTES


def test_triage_samples_twice_more_when_three_samples_are_not_decisive(tmp_path):
    samples = [[*NOISE, _cpu(_export(622))], [_cpu(_export(623))], [_export(624)], [_export(625, event="BufFileWrite")],
               [_export(626, event="DataFileRead")]]
    runner, result = _triage(tmp_path, samples)
    assert runner.calls.count("emergency.snapshot_capture") == running_sql.SAMPLES_MAX
    item = next(ev for ev in result.evidence if ev.source == running_sql.SOURCE)
    assert "5 次采样中 3 次在等待磁盘读写" in item.summary and "CPU 2 次" in item.summary
    assert [c["candidate_id"] for c in result.candidate_causes] == [item.id]
    _, cpu = _triage(tmp_path, samples, query=CPU_QUERY)          # 问 CPU 高:读盘为主的长语句不列
    assert cpu.candidate_causes == [] and not any(ev.source == running_sql.SOURCE for ev in cpu.evidence)


# 问 CPU 时补采只为数「此刻在 CPU 上的会话」(cpu_rank),最多凑满 cpu_rank.SAMPLES 次,不按长语句跟采到五次。
@pytest.mark.parametrize("query, samples_max", [(CPU_QUERY, cpu_rank.SAMPLES),
                                                ("昨晚 20:00 到 21:00 磁盘 IO 打满了，当时谁在读写？", 1),
                                                ("当前数据库版本是多少？", 1)])
def test_other_symptoms_past_windows_and_fact_questions_neither_sample_again_nor_list_it(tmp_path, query, samples_max):
    runner, result = _triage(tmp_path, [[_export(622)], [_export(623)], [_export(624)]], query=query)
    assert runner.calls.count("emergency.snapshot_capture") <= samples_max
    assert not any(ev.source == running_sql.SOURCE for ev in result.evidence)
    assert result.candidate_causes == []


def test_ledger_items_from_another_question_do_not_become_candidates(tmp_path):
    _, result = _triage(tmp_path, [[_export(622)], [_export(623)], [_export(624)]])
    assert candidate_causes(result.evidence, query_text=CPU_QUERY) == []
    assert candidate_causes(result.evidence, query_text="trade.t_cart 上的查询为什么慢") == []   # 点名了别的表
    assert candidate_causes(result.evidence, query_text=IO_QUERY, eval_window={"mode": "window"}) == []


def test_without_long_statements_triage_output_is_unchanged(tmp_path):
    runner, result = _triage(tmp_path, [NOISE])
    assert runner.calls.count("emergency.snapshot_capture") == 1
    assert result.candidate_causes == [] and result.stop_decision.code == "STOP_EVIDENCE_INSUFFICIENT"


def _diagnose(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    spec = importlib.util.spec_from_file_location("diagnose_running_sql", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_diagnose_triage_template_passes_the_evidence_gate(tmp_path, monkeypatch, capsys):
    cli = _diagnose(tmp_path, monkeypatch)
    runner = Runner([[*NOISE, _export(622)], [_export(623)], [_export(624)]])
    monkeypatch.setattr(cli, "_resolve_runner_and_key", lambda *_a, **_kw: (runner, "inst", None))
    assert cli.main(["triage", "--query", IO_QUERY]) == 0
    out = capsys.readouterr().out
    ledger = re.search(r"^台账文件：(.+)$", out, re.M)[1]
    template = json.loads(out.splitlines()[-2])
    assert template["status"] == "confirmed" and template["actions"]
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(template, ensure_ascii=False)))
    assert cli.main(["render", "--ledger", ledger, "--judgment", "-"]) == 0
    rendered = capsys.readouterr().out
    assert "证据门校验通过" in rendered and "pid=" + PID in rendered and SID in rendered
