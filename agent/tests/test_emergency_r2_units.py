"""应急止血快报(diagnose.py emergency,逻辑在 common/emergency.py)v1.6.1 r2。

回放评测新题世界里看到的(RUN-replay「新题世界顺带发现的技能问题」第 11 条):会话采样最多 50 行、等锁的排前面,
一百多个等锁会话就占满了,持锁的根会话(事务内空闲)和停在 COMMIT 上的第二拨一个都抓不到 —— 快报里根会话只剩
「未采到对应 PID」。现在取数行数放大,根会话写全,快报里再给一行「其余业务会话停在哪」。
会话号、语句都是编的。
"""
import pathlib
import sys
from dataclasses import dataclass, field

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import emergency  # noqa: E402


@dataclass
class _Res:
    rows: list = field(default_factory=list)
    ok: bool = True


def _row(sid, block=0, state="active", app="order-svc", query="UPDATE t SET v = v + 1 WHERE id = $1",
         event="transactionid", xact=30, client=1, user="app"):
    return {"pid": str(sid + 1), "sessionid": str(sid), "client_connection": client, "usename": user,
            "app_name": app, "state": state, "wait_status": "acquire lock" if block else "",
            "wait_event": event if block else "", "block_sessionid": block, "xact_sec": xact,
            "query_sec": 5, "query_sample": query}


ROOT = 100
WAITERS = [_row(1000 + i, block=ROOT) for i in range(120)]
COMMITS = [dict(_row(3000 + i, query="COMMIT"), wait_event="WALSync") for i in range(40)]
ROOT_ROW = _row(ROOT, state="idle in transaction", app="batch-job", user="batch_user", xact=1200,
                query="UPDATE t SET v = v - 1 WHERE id = $1")
BACKGROUND = [_row(9000 + i, client=0, app="WalWriter", query="") for i in range(3)]
CHAIN = _Res([{"sessionid": str(1000 + i), "block_sessionid": str(ROOT)} for i in range(120)])


def test_snapshot_limit_leaves_room_beyond_the_lock_waiters():
    assert emergency.SNAPSHOT_LIMIT >= 1000


def test_root_identity_comes_from_the_snapshot():
    snap = _Res(WAITERS + [ROOT_ROW] + COMMITS)
    text = "\n".join(emergency.blocker_lines(CHAIN, snap))
    for want in ("pid=101", "应用 batch-job", "账号 batch_user", "状态 idle in transaction", "事务已持续 1200 秒",
                 "下游受阻 120 个", "sessionid=100"):
        assert want in text, want
    assert "持锁事务空闲" in text


def test_root_outside_the_snapshot_is_said_plainly():
    text = "\n".join(emergency.blocker_lines(CHAIN, _Res(WAITERS)))
    assert "会话采样里没有它" in text


def test_second_wave_is_summarised():
    lines = emergency.snapshot_lines(_Res(WAITERS + [ROOT_ROW] + COMMITS + BACKGROUND))
    assert len(lines) == 1
    text = lines[0]
    assert "共 164 个" in text and "等锁 120 个" in text
    assert "不在等锁的活跃业务会话 40 个" in text and "COMMIT（等待事件 WALSync） 40 个" in text
    assert "WalWriter" not in text                                # 后台线程不算业务会话


def test_wait_status_is_shown_when_there_is_no_wait_event():
    """有的等待(如同步提交等日志落盘)只在等待状态里,等待事件是 none。"""
    rows = [dict(_row(3000 + i, query="COMMIT"), wait_status="wait wal sync", wait_event="none") for i in range(7)]
    text = emergency.snapshot_lines(_Res(rows))[0]
    assert "COMMIT（等待状态 wait wal sync） 7 个" in text


# ---------------------------------------------------------------- 同一任务跑了两份

CALL = "CALL s.p_batch('2026-01-01')"


def _pair_rows(root_xact=1, root_query_sec=2000, waiter_query=CALL, state="active"):
    root = dict(_row(ROOT, state=state, app="batch-job", query=CALL, xact=root_xact), query_sec=root_query_sec)
    waiter = dict(_row(200, block=ROOT, app="batch-job", query=waiter_query, xact=0), query_sec=1800)
    return _Res([root, waiter]), _Res([{"sessionid": "200", "block_sessionid": str(ROOT)}])


def test_same_statement_committing_in_batches_points_at_a_duplicate_run():
    snap, chain = _pair_rows()
    text = "\n".join(emergency.blocker_lines(chain, snap))
    assert "同一个任务被并发执行了两份" in text and "不默认哪一份" in text       # 处置口径同 lockwait / procinfo
    assert "pid 101 / sessionid 100（这条语句已运行 2000 秒）、pid 201 / sessionid 200（这条语句已运行 1800 秒）" in text
    assert "才可人工断开" not in text


def test_duplicate_hint_needs_the_same_statement_and_batched_commits():
    for snap, chain in (_pair_rows(waiter_query="CALL s.p_other()"),      # 等它的不是同一条语句
                        _pair_rows(root_xact=2000, root_query_sec=5),     # 一个长事务里的语句,没有分批提交
                        _pair_rows(state="idle in transaction")):         # 空闲持锁:最后语句不是正在跑的
        text = "\n".join(emergency.blocker_lines(chain, snap))
        assert "并发执行了两份" not in text and "才可人工断开" in text


def test_full_snapshot_says_it_may_be_incomplete():
    text = emergency.snapshot_lines(_Res(WAITERS), limit=len(WAITERS))[0]
    assert "取满了 120 行上限" in text


def test_failed_snapshot_adds_nothing():
    assert emergency.snapshot_lines(_Res([], ok=False)) == []


def test_wraparound_autovacuum_root_is_not_cancelled():
    root = _row(ROOT, app="AutoVacWorker", query="autovacuum: VACUUM s.t (to prevent wraparound)", user="rdsAdmin")
    text = "\n".join(emergency.blocker_lines(CHAIN, _Res(WAITERS + [root])))
    assert "不要取消或断开" in text
    assert "才可人工断开" not in text
