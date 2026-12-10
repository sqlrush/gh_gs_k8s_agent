"""此刻会话的构成(common/triage/session_mix.py,1.6.1-r2)。

机制:首诊原先从会话采样里只数「等锁的有多少」。同步备变慢时停在提交上的一拨(wait wal sync,不在阻塞链上)、
常量拼进语句的一拨(同一写法、语句号各不相同)都没有候选,模型只答锁或只答一条语句。现在从同一份采样再算三样:
活跃会话按等待状态的分布(摘要总会列出)、停在日志同步上的一拨(候选,补取复制分段作佐证)、同一应用拼常量的一拨(候选)。
"""
import json

import pytest

from common.evidence import action_policy
from common.evidence.ledger import from_triage_pack
from common.evidence.schema import ActionItem
from common.evidence.submission import prepare_submission
from common.triage import pack, running_sql, session_mix, summary
from common.triage.candidates import action_candidates
from test_triage_running_sql_units import _row  # noqa: E402

STUCK = "柜面业务从十几分钟前开始大面积卡住，应用一直在报超时，帮我查一下原因"
CPU = "CPU 一直很高，帮忙看看"
UPD = "UPDATE s1.t_acc SET amt = amt + $1 WHERE id = $2"
LITERAL = "SELECT a.k, a.v, b.name FROM s2.t_tag a JOIN s2.t_def b ON b.code = a.code WHERE a.k IN (%d, %d) AND a.v > '%s'"


def _commit(n, app):
    return _row(1000 + n, secs=0, status="wait wal sync", event="none", sql_id="777", query="COMMIT", app=app,
                user="w_user")


def _locked(n):
    return _row(2000 + n, secs=5, status="acquire lock", event="transactionid", sql_id="555", query=UPD,
                app="app-a", block="9001")


def _literal(n):
    return _row(3000 + n, secs=0, status="none", event="none", sql_id=str(40000 + n), query=LITERAL % (n, n + 7, "x%d" % n),
                app="app-c", user="c_user")


LAG_ROW = {"application_name": "standby_x", "client_addr": "10.9.0.2", "state": "Streaming", "sync_state": "Sync",
           "lag_bytes": 300 << 20, "send_lag_bytes": 0, "write_lag_bytes": 1 << 20, "flush_lag_bytes": 0,
           "replay_lag_bytes": 299 << 20}


class Runner:
    def __init__(self, snapshot, *, lag=(LAG_ROW,)):
        self.snapshot, self.lag, self.calls = snapshot, list(lag), []

    def run(self, name, values=None):
        self.calls.append(name)
        if name == "emergency.snapshot_capture":
            return list(self.snapshot)
        if name == "health.replication":
            return list(self.lag)
        return []


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(running_sql, "SAMPLE_INTERVAL_S", 0.0)


def _triage(tmp_path, snapshot, query=STUCK, **kw):
    runner = Runner(snapshot, **kw)
    return runner, pack.collect_triage(runner, query_text=query, kb_dir=tmp_path / "missing", detail_dir=tmp_path)


def test_wait_mix_counts_active_foreground_sessions_by_wait_status():
    rows = [*(_commit(n, "app-a") for n in range(3)), *(_locked(n) for n in range(2)),
            _row(1, secs=0, status="none", event="none", app="app-b"),
            _row(2, secs=0, status="none", event="none", client=0, app="bg"),          # 后台线程不算
            _row(3, secs=0, status="none", event="none", state="idle", app="app-b")]   # 空闲不算
    (item,) = session_mix.wait_mix(rows)
    assert item["value"] == 6 and item["source"] == session_mix.WAIT_SOURCE and "objects" not in item
    assert item["summary"] == ("同次会话采样中活跃前台会话 6 个，按等待状态：wait wal sync 3 个（app-a 3 个）；"
                               "acquire lock 2 个（app-a 2 个）；在 CPU 上（无等待） 1 个（app-b 1 个）")


def test_commit_waiters_need_enough_sessions_outside_lock_chains():
    few = [_commit(n, "app-a") for n in range(session_mix.COMMIT_MIN - 1)]
    assert session_mix.commit_evidence(few) == ()
    chained = [{**_commit(n, "app-a"), "block_sessionid": "9"} for n in range(20)]
    assert session_mix.commit_evidence(chained) == ()                       # 在阻塞链上的不算
    diluted = [*(_commit(n, "app-a") for n in range(10)),
               *(_row(100 + n, secs=0, status="none", event="none") for n in range(90))]
    assert session_mix.commit_evidence(diluted) == ()                       # 占比不到门槛


def test_commit_waiters_become_evidence_with_apps_statement_and_setting():
    rows = [*(_commit(n, "app-a") for n in range(12)), *(_commit(20 + n, "app-b") for n in range(3)),
            *(_locked(n) for n in range(10))]
    (item,) = session_mix.commit_evidence(rows, "on")
    assert item["value"] == 15 and item["contribution_pct"] == 60.0
    assert item["objects"] == (session_mix.COMMIT_OBJECT, "app-a", "app-b", "777")
    assert item["summary"] == ("同次会话采样中 15/25 个活跃前台会话（占 60.0%）在等待日志同步到备机确认（等待状态 wait wal sync），"
                               "不在任何阻塞链上：app-a 12 个、app-b 3 个；其中 15 个的当前语句是 777（COMMIT）；"
                               "主库提交方式 synchronous_commit = on")


def test_triage_gives_lock_and_commit_candidates_with_replication_support(tmp_path):
    snapshot = [*(_commit(n, "app-a") for n in range(15)), *(_locked(n) for n in range(12))]
    runner, result = _triage(tmp_path, snapshot)
    assert "health.replication" in runner.calls                             # 有一拨停在提交上:补取复制分段
    commit = next(ev for ev in result.evidence if ev.source == session_mix.COMMIT_SOURCE)
    lag = next(ev for ev in result.evidence if ev.source == "triage.replication")
    mix = next(ev for ev in result.evidence if ev.source == session_mix.WAIT_SOURCE)
    cause = next(c for c in result.candidate_causes if c["candidate_id"] == commit.id)
    assert (cause["title"], cause["primary_object"]) == (session_mix.COMMIT_TITLE, session_mix.COMMIT_OBJECT)
    assert cause["evidence_ids"] == [commit.id, mix.id, lag.id]
    choice = next(c for c in action_candidates(result) if c["cause_candidate_id"] == commit.id)
    action = ActionItem.from_dict(choice["action"])
    assert choice["candidate_id"] == "A-%s-CHECK" % commit.id and action.executor == "DBA"
    assert list(action_policy.field_errors(action)) == []
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    assert len(out.encode("utf-8")) <= summary.MAX_SUMMARY_BYTES
    assert "候选 %s %s" % (commit.id, session_mix.COMMIT_TITLE) in out and "- [%s] 同次会话采样中 15/27" % commit.id in out
    sample = json.loads(out.rstrip("\n").split("\n")[-2])
    assert {r["candidate_id"] for r in sample["root_causes"]} >= {commit.id}
    checked = prepare_submission(from_triage_pack(result, query_text=STUCK), sample)
    assert checked.result.ok, checked.result.violations


def test_no_commit_wave_no_extra_replication_call(tmp_path):
    runner, result = _triage(tmp_path, [_locked(n) for n in range(12)])
    assert "health.replication" not in runner.calls
    assert not any(ev.source == session_mix.COMMIT_SOURCE for ev in result.evidence)
    assert any(ev.source == session_mix.WAIT_SOURCE for ev in result.evidence)


def test_literal_sql_cohort_is_one_app_one_shape_many_statement_ids():
    rows = [_literal(n) for n in range(10)]
    (item,) = session_mix.cohort_evidence([rows])
    assert item["objects"][0] == "app-c" and item["value"] == 10
    assert "应用 app-c 有 10 个次活跃会话在执行同一种写法的语句" in item["summary"]
    assert "语句号却有 10 个（互不相同占 100.0%），其中 10 个次在 CPU 上" in item["summary"]


@pytest.mark.parametrize("rows", [
    [_row(n, secs=0, status="none", event="none", sql_id="888", query=UPD, app="app-d") for n in range(20)],   # 同一条语句
    [_row(n, secs=0, status="none", event="none", sql_id=str(n + 1), query="SELECT %s FROM s.t%d" % ("c" * n, n),
          app="app-e") for n in range(20)],                                                                   # 写法各不相同
    [_literal(n) for n in range(session_mix.COHORT_MIN - 1)],                                                   # 不够多
])
def test_no_cohort_for_bound_statements_different_shapes_or_too_few(rows):
    assert session_mix.cohort_evidence([rows]) == ()


def test_cpu_question_gives_the_cohort_candidate_with_a_rewrite_and_a_check(tmp_path):
    _, result = _triage(tmp_path, [_literal(n) for n in range(10)], query=CPU)
    item = next(ev for ev in result.evidence if ev.source == session_mix.COHORT_SOURCE)
    (cause,) = [c for c in result.candidate_causes if c["candidate_id"] == item.id]
    assert (cause["title"], cause["primary_object"]) == (session_mix.COHORT_TITLE, "应用 app-c")
    choices = [c for c in action_candidates(result) if c["cause_candidate_id"] == item.id]
    assert [c["candidate_id"] for c in choices] == ["A-%s-SQL" % item.id, "A-%s-CHECK" % item.id]
    for choice in choices:
        assert list(action_policy.field_errors(ActionItem.from_dict(choice["action"]))) == []
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    sample = json.loads(out.rstrip("\n").split("\n")[-2])
    checked = prepare_submission(from_triage_pack(result, query_text=CPU), sample)
    assert checked.result.ok, checked.result.violations


def test_cohort_is_not_a_candidate_for_unrelated_questions(tmp_path):
    _, result = _triage(tmp_path, [_literal(n) for n in range(10)], query="主备复制落后多少")
    assert any(ev.source == session_mix.COHORT_SOURCE for ev in result.evidence)
    assert not any(c["title"] == session_mix.COHORT_TITLE for c in result.candidate_causes)


def test_wait_mix_is_listed_even_when_a_candidate_does_not_use_it(tmp_path):
    _, result = _triage(tmp_path, [_locked(n) for n in range(12)])
    mix = next(ev for ev in result.evidence if ev.source == session_mix.WAIT_SOURCE)
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    assert "- [%s] 同次会话采样中活跃前台会话 12 个" % mix.id in out


# ---- r2:停在提交上的一拨只在「占比明显高于同步提交常态 + 题面问写路径症状」时才升为候选 ----
# 三种形态(数值虚构、形态与回放冒烟一致):同步备真变慢时四成多活跃会话停在提交上,题面说业务卡住、超时;
# 背景噪声是开着同步提交、写入频繁时任何一刻都有两成多会话各等几毫秒,题面问的是内存或复制落后。
MEMORY_Q = "内存一直在涨，是什么占的"
REPL_Q = "备库落后越来越多，是网络慢还是主库写得太猛"


def _other(n):
    return _row(4000 + n, secs=0, status="none", event="none", sql_id="888", query="SELECT 1", app="app-d")


def _shape(waiting, others):
    return [*(_commit(n, "app-a") for n in range(waiting)), *(_other(n) for n in range(others))]


@pytest.mark.parametrize("query,waiting,others,expected", [
    (STUCK, 123, 155, True),          # 四成多停在提交上,题面:业务卡住、超时 → 候选
    (MEMORY_Q, 11, 38, False),        # 两成多,题面问内存 → 只作背景
    (REPL_Q, 11, 30, False),          # 两成多,题面问复制落后(「写得太猛」不是写路径慢的症状)→ 只作背景
    (MEMORY_Q, 123, 155, False),      # 占比再高,题面不是写路径症状也不出
    (STUCK, 11, 38, False),           # 题面对得上,占比只是常态 → 不出
])
def test_commit_wave_is_a_candidate_only_when_strong_and_asked(tmp_path, query, waiting, others, expected):
    _, result = _triage(tmp_path, _shape(waiting, others), query=query)
    commit = [ev for ev in result.evidence if ev.source == session_mix.COMMIT_SOURCE]
    assert commit, "背景证据照记"
    titles = {c["title"] for c in result.candidate_causes}
    assert (session_mix.COMMIT_TITLE in titles) is expected


@pytest.mark.parametrize("text,expected", [
    ("转账从十几分钟前开始大面积卡住", True), ("下单接口一直超时", True), ("支付失败越来越多", True),
    ("提交很慢", True), ("写入变慢了", True), ("内存一直在涨", False), ("备库落后，是网络慢还是主库写得太猛", False),
    ("CPU 一直很高", False), ("连接数快满了", False),
])
def test_write_symptom_words(text, expected):
    assert session_mix.write_symptom(text) is expected
