"""高频短事务排队与自治事务会话(v1.7.3)。

小表的一行被高频「先锁后改」时,锁链上总有一个根挡住一长队会话;根的事务只持续几百毫秒、持锁者在轮换。
锁等待结论与首诊候选原先都写成「根会话持锁」、处置是核对或结束根会话。这里核对:
  · 判据只看同一次锁链读数(根 active、事务很短、挡住一长队、等待比根的事务还久或同一条语句);
  · 长事务持锁、等待者少时照旧是普通持锁;
  · 自治事务会话(应用名 autonomoustransaction)与候选调用方从会话采样里分开数,调用方不算「在 CPU 上」;
  · 首诊出取过程定义的分支。
用假 runner、手工构造的读数,不连库;会话号、表名、语句都是编的。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-lockwait" / "scripts"))

import lockwait  # noqa: E402
from common.triage import autonomous, dispatch, lock_dup, lock_hot  # noqa: E402
from common.triage.candidates import candidate_causes  # noqa: E402
from common.triage.pack import TriageEvidence  # noqa: E402

SQL = "SELECT v FROM s.counter WHERE k = $1 FOR UPDATE"


def _root_item(age="0.4", waiters=30, waited="2.0", state="active", app="autonomoustransaction", same=True):
    samples = tuple({"sessionid": str(500 + i), "holder_sessionid": str(400 + i), "app": app,
                     "query": SQL if same else "UPDATE s.other SET x = 1"} for i in range(6))
    summary = ("阻塞根会话 101(%s, state=%s，事务已持续 %ss，语句涉及 s.counter) 挡住 %d 个等待会话（等待方语句最长已运行 %ss），"
               "等待方 %s，持锁方语句 %s" % (app, state, age, waiters, waited, app, SQL))
    return TriageEvidence(id="E2", source="triage.lock_chain", category="lock", summary=summary,
                          metric="root_waiters", value=waiters, objects=("101", app, "s.counter", "101"),
                          waiter_statements=samples)


# ---------------------------------------------------------------- 判据

def test_short_root_with_long_queue_is_rotating():
    item = _root_item()
    assert lock_hot.rotating(item)
    assert lock_hot.autonomous_queue(item)
    assert "不是单一会话长时间持锁" in lock_hot.title(item)
    assert "0.4 秒" in lock_hot.basis(item) and "换过手" in lock_hot.basis(item)


def test_long_transaction_root_stays_an_ordinary_holder():
    assert not lock_hot.rotating(_root_item(age="900.0", waited="40.0"))


def test_few_waiters_is_not_a_queue():
    assert not lock_hot.rotating(_root_item(waiters=2))


def test_idle_in_transaction_root_is_not_rotating():
    assert not lock_hot.rotating(_root_item(state="idle in transaction"))


def test_short_root_needs_either_longer_wait_or_same_statement():
    assert not lock_hot.rotating(_root_item(waited="0.1", same=False))
    assert lock_hot.rotating(_root_item(waited="0.1", same=True))


def test_rotating_queue_is_not_reported_as_two_copies():
    """等待方与根执行同一条语句、但排着一长队:是热点排队,不是同一过程被拉起两份。"""
    item = _root_item()
    assert lock_dup.duplicate_statement(item) == ""


# ---------------------------------------------------------------- 首诊候选与处置

def test_candidate_title_and_context_for_rotating_autonomous_queue():
    auto = TriageEvidence(id="E9", source=autonomous.SOURCE, category="connection", summary="自治事务会话 40 个",
                          metric=autonomous.METRIC, value=40, objects=(autonomous.APP, "batch-a", "s.p_take"))
    found = candidate_causes([_root_item(), auto], query_text="接口超时，拿不到连接，帮忙看看")
    lock = next(c for c in found if c["candidate_id"] == "E2")
    assert lock["title"] == lock_hot.TITLE_AUTONOMOUS
    assert "E9" in lock["evidence_ids"]


def test_relief_text_does_not_ask_to_end_the_root():
    text = lock_hot.relief_text("应用负责人", True)
    assert "降低" in text and "结束" not in text
    assert "不要把结束根会话当止血" in lock_hot.RELIEF_RISK


def test_rotating_queue_actions_pass_the_action_gate():
    from common.evidence import action_policy
    from common.triage import candidates
    item = _root_item()
    actions = [candidates._lock_action(item), *candidates._extra_options(item, [item])]
    assert [a.priority for a in actions] == ["P0", "P1"]
    for action in actions:
        assert list(action_policy.field_errors(action)) == []


# ---------------------------------------------------------------- 自治事务会话与候选调用方

def _row(sid, app, user="u1", state="active", wait="", ip="10.1.1.1", query="SELECT 1", sql_id="7"):
    return {"pid": sid, "sessionid": sid, "client_connection": 1, "usename": user, "app_name": app, "client_ip": ip,
            "state": state, "wait_status": wait, "wait_event": "", "block_sessionid": 0, "query_sample": query,
            "unique_sql_id": sql_id}


def _snapshot():
    rows = [_row(i, autonomous.APP, ip="127.0.0.1", wait="acquire lock", query=SQL) for i in range(12)]
    rows += [_row(100 + i, "online-a", query="CALL s.p_take($1, $2)", sql_id="11") for i in range(8)]
    rows += [_row(200 + i, "batch-b", query="CALL s.p_take('K1', 5)", sql_id="12") for i in range(3)]
    rows += [_row(300, "other-c", user="u2", query="CALL s.p_take($1, $2)")]          # 账号不同:不算
    rows += [_row(301, "online-a", query="SELECT * FROM s.t WHERE id = 1")]            # 不是过程调用:不算
    return rows


def test_autonomous_evidence_counts_loopback_sessions_and_callers():
    (ev,) = autonomous.evidence(_snapshot())
    assert ev["value"] == 12
    assert "本机回环" in ev["summary"] and "127.0.0.1" in ev["summary"]
    assert "online-a 8 个" in ev["summary"] and "batch-b 3 个" in ev["summary"]
    assert "other-c" not in ev["summary"]
    assert ev["objects"][0] == autonomous.APP and "s.p_take" in ev["objects"]


def test_no_evidence_without_enough_autonomous_sessions():
    rows = [_row(i, autonomous.APP, ip="127.0.0.1") for i in range(3)] + [_row(9, "a", query="CALL s.p($1)")]
    assert autonomous.evidence(rows) == ()
    assert autonomous.caller_filter([rows]) is None


def test_callers_are_excluded_from_cpu_attribution():
    keep = autonomous.caller_filter([_snapshot()])
    assert keep is not None
    assert keep(_row(100, "online-a", query="CALL s.p_take($1, $2)"))
    assert not keep(_row(301, "online-a", query="SELECT * FROM s.t WHERE id = 1"))


def test_dispatch_adds_procedure_definition_branch():
    branches = dispatch.infer_candidate_branches(session_handle="h1", has_blocking_chain=True,
                                                 called_procs=("s.p_take",))
    proc = next(b for b in branches if b.id == "B_PROC")
    assert proc.skill == "gaussdb-procinfo" and proc.args[-1] == "s.p_take"


def test_dispatch_skips_procedure_branch_for_bad_name():
    branches = dispatch.infer_candidate_branches(has_blocking_chain=True, called_procs=("x; drop",))
    assert all(b.id != "B_PROC" for b in branches)


# ---------------------------------------------------------------- 锁等待此刻模式的结论

def _pair(w, h, wait="1.5", age="0.3", queued=False, app="autonomoustransaction"):
    return dict(waiter_pid=str(w), waiter_sessionid=str(w), waiter_mode="ExclusiveLock" if queued else "ShareLock",
                holder_pid=str(h), holder_sessionid=str(h), holder_mode="ExclusiveLock",
                locktype="tuple" if queued else "transactionid", lock_object="s.counter" if queued else "",
                locktag="tag%d" % (h if not queued else 1), waiter_wait_s=wait, waiter_user="u1", waiter_app=app,
                waiter_query=SQL, holder_state="active", holder_user="u1", holder_app=app,
                holder_xact_age_s=age, holder_query=SQL)


class _Runner:
    def __init__(self, pairs, edges):
        self._pairs, self._edges = pairs, edges

    def run(self, script, values=None):
        return {"lockwait.pairs": self._pairs, "lockwait.chain": self._edges}[script]


def _queue_report(age="0.3"):
    pairs = [_pair(11, 10, wait="0.3", age=age)] + [_pair(20 + i, 11, wait="1.8", age="", queued=True) for i in range(8)]
    edges = [{"sessionid": "11", "block_sessionid": "10"}] + [
        {"sessionid": str(20 + i), "block_sessionid": "11"} for i in range(8)]
    return lockwait.collect(_Runner(pairs, edges), limit=20)


def test_lockwait_conclusion_says_short_transactions_queue_and_not_to_end_root():
    md = lockwait.render_markdown(_queue_report())
    head = md[:md.index("## 阻塞明细")] if "## 阻塞明细" in md else md
    assert "高频短事务在同一对象上排队，不是单一会话长时间持锁" in head
    assert "不要把结束根会话当止血" in head
    assert "按应用汇总" in head and "autonomoustransaction" in head
    assert "gaussdb-procinfo" in head and "PRAGMA AUTONOMOUS_TRANSACTION" in head
    recovery = md[md.index("## 快速恢复操作"):]
    assert "高频短事务排队里排在最前的那个" in recovery


def test_lockwait_long_holder_has_no_queue_note():
    md = lockwait.render_markdown(_queue_report(age="600.0"))
    assert "高频短事务" not in md


# ---------------------------------------------------------------- 量级核对:自治事务会话与调用方算作已解释

def test_coverage_counts_autonomous_sessions_and_callers_for_rotating_queue():
    from common.triage import conn_mix
    mix = TriageEvidence(id="E8", source=conn_mix.MIX_SOURCE, category="connection", summary="客户端连接 900",
                         metric="client_connections", value=900, breakdown=(("active", 540), ("idle", 360)))
    lock = _root_item(waiters=170)
    auto = TriageEvidence(id="E9", source=autonomous.SOURCE, category="connection", summary="自治事务会话 240 个",
                          metric=autonomous.METRIC, value=240, objects=(autonomous.APP,),
                          breakdown=((autonomous.ACTIVE_KEY, 240), (autonomous.CALLERS_KEY, 250)))
    cov = conn_mix.coverage([mix, lock, auto], [{"candidate_id": "E2"}])
    assert cov.explained == 490 and not cov.short
    plain = conn_mix.coverage([mix, lock], [{"candidate_id": "E2"}])
    assert plain.explained == 170


def test_coverage_ignores_autonomous_counts_for_an_ordinary_holder():
    from common.triage import conn_mix
    mix = TriageEvidence(id="E8", source=conn_mix.MIX_SOURCE, category="connection", summary="客户端连接 900",
                         metric="client_connections", value=900, breakdown=(("active", 540),))
    lock = _root_item(age="900.0", waited="40.0", waiters=170)
    auto = TriageEvidence(id="E9", source=autonomous.SOURCE, category="connection", summary="x",
                          metric=autonomous.METRIC, value=240, breakdown=((autonomous.ACTIVE_KEY, 240),
                                                                          (autonomous.CALLERS_KEY, 250)))
    assert conn_mix.coverage([mix, lock, auto], [{"candidate_id": "E2"}]).explained == 170


def test_autonomous_evidence_carries_breakdown_for_coverage():
    (ev,) = autonomous.evidence(_snapshot())
    assert dict(ev["breakdown"]) == {autonomous.ACTIVE_KEY: 12, autonomous.CALLERS_KEY: 11}
