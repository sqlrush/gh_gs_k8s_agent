"""lockwait 此刻模式(v1.6.1 r2):结论在前、防回卷清理不给取消、等待者多时不列全、轮流互等。

回放评测新题世界里看到的四处(RUN-replay「新题世界顺带发现的技能问题」第 1、8、36 条与输出前置):
  · 根会话是防回卷的自动清理时,「快速恢复操作」照搬普通会话的话术,往「取消它」引;
  · 根会话挡住几百个会话时,「阻塞链与根」把全部会话号写成一行(几 KB);
  · 两个会话交替持锁、彼此短暂等待时,成对明细与阻塞链两条查询之间方向翻了,报成「未能确认根 holder」;
  · 根阻塞者的应用、账号、状态、事务时长只在输出末尾,只读前一段的人看不到。
用假 runner,不连库;会话号、语句都是编的。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-lockwait" / "scripts"))

import lockwait  # noqa: E402
import nowsummary  # noqa: E402
from common import lockholder  # noqa: E402
from recovery import ids_text, kill_for  # noqa: E402


def _pair(**kw):
    base = dict(waiter_pid="1002", waiter_sessionid="2260", waiter_mode="ShareLock",
                holder_pid="1001", holder_sessionid="2259", holder_mode="ExclusiveLock",
                locktype="transactionid", lock_object="", locktag="t1", waiter_wait_s="40.0",
                waiter_user="app", waiter_app="order-svc", waiter_query="UPDATE t SET v = v + 1 WHERE id = $1",
                holder_state="idle in transaction", holder_user="batch_user", holder_app="batch-job",
                holder_xact_age_s="900.0", holder_query="UPDATE t SET v = v - 1 WHERE id = $1")
    base.update(kw)
    return base


class _Runner:
    def __init__(self, pairs, edges):
        self._pairs, self._edges = pairs, edges

    def run(self, script, values=None):
        return {"lockwait.pairs": self._pairs, "lockwait.chain": self._edges}[script]


def _edges(*pairs):
    return [{"sessionid": str(w), "block_sessionid": str(h)} for w, h in pairs]


# ---------------------------------------------------------------- 结论在前

def test_conclusion_with_root_identity_comes_before_the_details():
    rep = lockwait.collect(_Runner([_pair()], _edges((2260, 2259))), limit=20)
    md = lockwait.render_markdown(rep)
    head = md[:md.index("## 阻塞明细")]
    assert "## 结论" in head
    for want in ("会话 2259", "pid 1001", "应用 batch-job", "账号 batch_user", "状态 idle in transaction",
                 "事务已持续 900.0 秒", "直接或间接挡住 1 个会话"):
        assert want in head, want


def test_conclusion_names_a_root_missing_from_the_pairs_without_inventing_its_identity():
    """根只在阻塞链里(成对明细里不是持有方):如实说取不到,不编应用和状态。"""
    rep = lockwait.collect(_Runner([_pair(waiter_sessionid="3", holder_sessionid="2")],
                                   _edges((3, 2), (2, 1))), limit=20)
    md = lockwait.render_markdown(rep)
    head = md[:md.index("## 阻塞明细")]
    assert "会话 1，直接或间接挡住 2 个会话" in head and "未取到" in head


def test_conclusion_names_the_intermediate_link_that_queues_many_sessions():
    """等锁的 DDL 自己在等根,后面排着一队与持锁者并不冲突的读请求:结论里点出这一环(处置的第二条路)。"""
    ddl = _pair(waiter_sessionid="3000", waiter_pid="31", waiter_app="ops-tool", waiter_mode="AccessExclusiveLock",
                holder_mode="AccessShareLock", locktype="relation", lock_object="s.t", waiter_wait_s="600.0",
                waiter_query="ALTER TABLE s.t ADD COLUMN c int")
    readers = [_pair(waiter_sessionid=str(4000 + i), waiter_pid=str(400 + i), waiter_mode="AccessShareLock",
                     holder_mode="AccessShareLock", locktype="relation", lock_object="s.t", waiter_wait_s="30.0",
                     waiter_query="SELECT * FROM s.t WHERE id = $1") for i in range(5)]
    edges = _edges((3000, 2259), *[(4000 + i, 3000) for i in range(5)])
    md = lockwait.render_markdown(lockwait.collect(_Runner([ddl] + readers, edges), limit=20))
    head = md[:md.index("## 阻塞明细")]
    assert "直接或间接挡住 6 个会话" in head
    line = next(x for x in head.splitlines() if "中间一环" in x)
    assert "会话 3000（应用 ops-tool）自己在等根会话 2259，后面又排着 5 个会话" in line and "ALTER TABLE" in line
    assert "撤回" in line


def test_first_waiter_on_a_hot_row_is_not_an_intermediate_link():
    """热点行:第一个等待者已经拿到行锁、在等根的事务号,后面的会话等它的行锁 —— 撤回它没用,不点名。"""
    first = _pair(waiter_sessionid="3000", holder_sessionid="2259")
    behind = [_pair(waiter_sessionid=str(4000 + i), holder_sessionid="3000", locktype="tuple",
                    waiter_mode="ExclusiveLock", holder_mode="ExclusiveLock", holder_state="active")
              for i in range(5)]
    edges = _edges((3000, 2259), *[(4000 + i, 3000) for i in range(5)])
    md = lockwait.render_markdown(lockwait.collect(_Runner([first] + behind, edges), limit=20))
    assert "中间一环" not in md


def test_queue_recorded_backwards_by_the_chain_is_not_taking_turns():
    """W 等 H、H 又在等根;阻塞链把队列顺序记成 H 等 W —— 是排队,不是轮流互等。"""
    pairs = [_pair(waiter_sessionid="3000", holder_sessionid="2259"),
             _pair(waiter_sessionid="3001", holder_sessionid="3000", locktype="tuple", waiter_mode="ExclusiveLock",
                   holder_mode="ExclusiveLock", holder_state="active")]
    rep = lockwait.collect(_Runner(pairs, _edges((3000, 3001), (3001, 2259))), limit=20)
    assert nowsummary.flipped(rep) == []


def test_a_single_queued_waiter_is_not_called_out():
    edges = _edges((2260, 2259), (2261, 2260))
    pairs = [_pair(), _pair(waiter_sessionid="2261", holder_sessionid="2260")]
    md = lockwait.render_markdown(lockwait.collect(_Runner(pairs, edges), limit=20))
    assert "中间一环" not in md


# ---------------------------------------------------------------- 等待者多时只列前几个

def test_hundreds_of_waiters_are_counted_not_listed():
    n = 300
    pairs = [_pair(waiter_sessionid=str(5000 + i), waiter_pid=str(9000 + i)) for i in range(n)]
    edges = _edges(*[(5000 + i, 2259) for i in range(n)])
    md = lockwait.render_markdown(lockwait.collect(_Runner(pairs, edges), limit=20))
    line = next(x for x in md.splitlines() if x.startswith("- 根会话 2259 最终挡住"))
    assert "最终挡住 300 个会话" in line and "等 300 个" in line
    assert len(line) < 200
    assert "5299" not in line


def test_ids_text_keeps_short_lists_whole():
    assert ids_text([1, 2, 3]) == "1、2、3"
    assert ids_text(range(7)) == "0、1、2、3、4等 7 个"


# ---------------------------------------------------------------- 自动清理

WRAP = "autovacuum: VACUUM s.t (to prevent wraparound)"


def test_wraparound_autovacuum_root_gets_no_cancel_fallback():
    k = kill_for(dict(holder_pid=11, holder_sessionid=12, holder_state="active",
                      holder_app="AutoVacWorker", holder_query=WRAP))
    assert k.function == "" and k.sql == ""
    assert "不要取消或断开" in k.why


def test_plain_autovacuum_root_is_told_apart_from_wraparound():
    k = kill_for(dict(holder_pid=11, holder_sessionid=12, holder_state="active",
                      holder_app="AutoVacWorker", holder_query="autovacuum: VACUUM s.t"))
    assert k.function == "pg_cancel_session"
    assert k.why == lockholder.AUTOVACUUM_ADVICE


def test_business_root_keeps_the_old_wording():
    k = kill_for(dict(holder_pid=11, holder_sessionid=12, holder_state="active",
                      holder_app="order-svc", holder_query="UPDATE t SET v = 1"))
    assert k.function == "pg_cancel_session" and "应用负责人" in k.why


def test_wraparound_root_report_has_no_dba_cancel_line():
    pair = _pair(holder_state="active", holder_app="AutoVacWorker", holder_user="rdsAdmin",
                 holder_query=WRAP, locktype="relation", waiter_mode="ShareLock",
                 holder_mode="ShareUpdateExclusiveLock", lock_object="s.t",
                 waiter_query="CREATE INDEX i ON s.t (c)")
    md = lockwait.render_markdown(lockwait.collect(_Runner([pair], _edges((2260, 2259))), limit=20))
    assert "防回卷" in md[:md.index("## 阻塞明细")]
    recovery = md[md.index("## 快速恢复操作"):]
    assert "不要取消或断开" in recovery
    assert "人工取消该会话正在执行的语句" not in recovery and "人工断开该会话" not in recovery


def test_autovacuum_kind_reads_only_what_the_session_reports():
    assert lockholder.autovacuum_kind("AutoVacWorker", WRAP) == "wraparound"
    assert lockholder.autovacuum_kind("", "autovacuum: ANALYZE s.t") == "autovacuum"
    assert lockholder.autovacuum_kind("order-svc", "VACUUM s.t") == ""


# ---------------------------------------------------------------- 轮流互等

CALL = "CALL s.p_batch('2026-01-01')"


def _flip_runner(same=True):
    pair = _pair(waiter_sessionid="7001", waiter_pid="71", holder_sessionid="7002", holder_pid="72",
                 holder_state="active", holder_app="batch-job", waiter_app="batch-job", waiter_wait_s="2400.0",
                 waiter_query=CALL, holder_query=CALL if same else "CALL s.p_other()")
    return _Runner([pair], _edges((7002, 7001)))       # 阻塞链取数时方向已经翻了


def test_direction_flip_between_queries_is_reported_as_taking_turns():
    md = lockwait.render_markdown(lockwait.collect(_flip_runner(), limit=20))
    head = md[:md.index("## 阻塞明细")]
    assert "轮流互等" in head and "没有固定的根" in head
    assert "不是这一次锁等待的时长" in head            # 2400 秒是 CALL 已跑的时长
    assert "自动重试或重复触发" in head                # 两边是同一条语句:重复拉起的处置(common/reentry_guard)
    assert "调大锁等待超时" in head
    recovery = md[md.index("## 快速恢复操作"):]
    assert "未能确认根 holder" not in recovery and "轮流互等" in recovery


def test_taking_turns_on_different_statements_does_not_claim_a_duplicate_run():
    md = lockwait.render_markdown(lockwait.collect(_flip_runner(same=False), limit=20))
    assert "轮流互等" in md and "自动重试或重复触发" not in md


def test_a_real_deadlock_is_not_taken_for_turn_taking():
    """两个方向的边同时在阻塞链里是死锁环,照旧报死锁。"""
    rep = lockwait.collect(_Runner([_pair(waiter_sessionid="7001", holder_sessionid="7002")],
                                   _edges((7001, 7002), (7002, 7001))), limit=20)
    assert nowsummary.flipped(rep) == []
    assert any(f.code == "LOCK_DEADLOCK" for f in rep.findings)


def test_same_statement_turn_taking_gets_a_manual_recovery_step():
    md = lockwait.render_markdown(lockwait.collect(_flip_runner(), limit=20))
    head = md[:md.index("## 阻塞明细")]
    assert "两个会话在执行同一条语句" in head and "自动重试或重复触发" in head
    recovery = md[md.index("## 快速恢复操作"):]
    line = next(x for x in recovery.splitlines() if "会话 7001 ⇄ 7002" in x)
    assert "需人工执行" in line and "自动重试或重复触发" in recovery


def test_different_statement_turn_taking_points_at_lock_order():
    recovery = lockwait.render_markdown(lockwait.collect(_flip_runner(same=False), limit=20))
    line = next(x for x in recovery.splitlines() if "会话 7001 ⇄ 7002" in x)
    assert "加锁顺序" in line and "重复" not in line


# ---------------------------------------------------------------- 等待方语句已运行 ≠ 本次锁等待

def test_statement_age_longer_than_the_holder_transaction_caps_the_lock_wait():
    """等待方语句(如存储过程调用)已跑 2400 秒,持有方事务才 1 秒:这次锁等待最多 1 秒。"""
    assert lockwait._wait_display(_pair(waiter_wait_s="2400.0", holder_xact_age_s="1.0")) == "2400.0（本次锁等待≤1.0）"
    assert lockwait._wait_display(_pair(waiter_wait_s="40.0", holder_xact_age_s="900.0")) == "40.0"
    assert lockwait._wait_display(_pair(waiter_wait_s="40.0", holder_xact_age_s=None)) == "40.0"
    assert lockwait._wait_display(_pair(waiter_wait_s=None)) == "未知"
    # 会话级咨询锁可以跨事务持有,持有方事务时长不是上限
    assert lockwait._wait_display(_pair(locktype="advisory", waiter_wait_s="2400.0", holder_xact_age_s="1.0")) == "2400.0"


def test_detail_column_says_statement_age_not_wait():
    md = lockwait.render_markdown(lockwait.collect(_Runner([_pair()], _edges((2260, 2259))), limit=20))
    assert "等待方语句已运行(秒)" in md and "等待方语句运行秒数" not in md


# ---------------------------------------------------------------- 方向没翻的「同一作业两份」

def _dup_runner(holder_xact="0.9", waiter_age="2100.0", same=True, state="active"):
    pair = _pair(waiter_sessionid="7001", waiter_pid="71", holder_sessionid="7002", holder_pid="72",
                 holder_state=state, holder_app="batch-job", waiter_app="batch-job", waiter_wait_s=waiter_age,
                 holder_xact_age_s=holder_xact, waiter_query=CALL, holder_query=CALL if same else "CALL s.p_other()")
    return _Runner([pair], _edges((7001, 7002)))         # 两条查询方向一致


def test_same_statement_with_batched_commits_is_two_copies_not_a_root():
    md = lockwait.render_markdown(lockwait.collect(_dup_runner(), limit=20))
    head = md[:md.index("## 阻塞明细")]
    assert "同一作业的两份在互相等待" in head and "自动重试或重复触发" in head and "需人工执行" in head
    assert "根阻塞者" not in head
    recovery = md[md.index("## 快速恢复操作"):]
    assert "人工取消该会话正在执行的语句" not in recovery and "自动重试或重复触发" in recovery
    assert "7001" in recovery and "7002" in recovery


def test_hot_row_queue_on_one_statement_is_not_taken_for_two_copies():
    """同一条 UPDATE 在热点行上排队:持有方事务比等待方语句早开始,照旧按根处理。"""
    for runner in (_dup_runner(holder_xact="900.0", waiter_age="40.0"),      # 持有方事务更早
                   _dup_runner(holder_xact="0.9", waiter_age="30.0"),        # 等待方语句不够久
                   _dup_runner(same=False),                                   # 不是同一条语句
                   _dup_runner(state="idle in transaction")):                 # 持有方没在执行
        md = lockwait.render_markdown(lockwait.collect(runner, limit=20))
        assert "同一作业的两份" not in md and "根阻塞者" in md


def test_holder_that_is_itself_queued_is_not_taken_for_two_copies():
    """排队里的前一个也在跑同一条语句:它自己在等锁,不是「同一作业的另一份」。"""
    runner = _dup_runner()
    runner._edges = _edges((7001, 7002), (7002, 7003))
    md = lockwait.render_markdown(lockwait.collect(runner, limit=20))
    assert "同一作业的两份" not in md


def test_missing_pairs_or_edges_do_not_imply_no_blocking():
    from types import SimpleNamespace
    from common.grmp import stale
    for missing in ("lockwait.pairs", "lockwait.chain"):
        r = _Runner([], [])
        r.client = SimpleNamespace(registered=lambda name: name != missing)
        rep = lockwait.collect(stale.Guard(r), 10)
        for text in (lockwait.render_markdown(rep), lockwait.to_json(rep)):
            assert "没有锁等待" not in text and "未核实" in text
        r = _Runner([_pair()], _edges((2260, 2259)))
        r.client = SimpleNamespace(registered=lambda name: name != missing)
        rep = lockwait.collect(stale.Guard(r), 10)
        assert rep.pairs or rep.edges
        assert "2260" in lockwait.render_markdown(rep)
