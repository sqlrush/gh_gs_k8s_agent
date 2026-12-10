"""此刻锁等待占比(E1)挂锁链根:会话快照与锁链查询方向相反时(common/triage/pack._realtime_lock_model)。

机制:会话快照(emergency.snapshot_capture)和锁链查询相隔一两秒。两份作业轮流互等时,锁链里是「乙等甲」,快照里可能
已经变成「甲等乙」。原先只数沿等待链走到根的等锁者,方向一反就是 0,E1 的对象只剩「锁等待」、挂不进锁候选的证据组。
现在:只有一条锁链、用根数出的和快照里等锁总数对不上时,把链上其他参与方各当一次终点再数;等在链上任一参与方身上
的都算这条链,根照旧填锁链的根。多条锁链时不走这一步,不跨链归并。会话号是虚构的。
"""
from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from common.triage import pack  # noqa: E402
from common.triage import time_model as tmodel  # noqa: E402
from common.triage.lock_chain import LockChainSummary  # noqa: E402


def row(sid, blocker="0", state="active"):
    return {"sessionid": sid, "block_sessionid": blocker, "client_connection": "1", "state": state}


def chain(*roots):
    """roots: (根, [(等待方, 持锁方), ...]) —— 与 lock_chain 的 root_sessions 同形(waiter_statements 记每条边)。"""
    obs = tuple({"sessionid": r, "waiter_statements": tuple({"sessionid": w, "holder_sessionid": h} for w, h in edges)}
                for r, edges in roots)
    return LockChainSummary(edge_count=sum(len(e) for _, e in roots), root_sessions=obs,
                            total_waiters=sum(len(e) for _, e in roots))


BUSY = [row(str(900 + i)) for i in range(48)]          # 其余在跑、不等锁的前台会话
ONE_CHAIN = chain(("101", [("202", "101")]))           # 锁链:202 等 101


def model(locks, sessions):
    tm, share = pack._realtime_lock_model(locks, tmodel.TimeModelSummary(), sessions)
    items = []
    tmodel.add_evidence(lambda *a, **kw: items.append(kw), tm)
    return tm, share, items[0]


def test_same_direction_as_the_chain_hangs_the_root_as_before():
    tm, share, e1 = model(ONE_CHAIN, BUSY + [row("101"), row("202", "101")])
    assert tm.realtime_lock_root == "101" and tm.dominant_wait_class == "LOCK_EVENT"
    assert e1["objects"] == ("锁等待", "101") and share == 2.0


def test_snapshot_taken_the_other_way_round_still_hangs_the_root():
    """快照里是 101 等 202(锁链里是 202 等 101):等在链上参与方 202 身上,同一条链,E1 照旧挂根 101。"""
    tm, share, e1 = model(ONE_CHAIN, BUSY + [row("101", "202"), row("202")])
    assert tm.realtime_lock_root == "101"
    assert e1["objects"] == ("锁等待", "101")
    assert share == 2.0 and tm.dominant_pct == 2.0          # 与同方向时一样


def test_a_waiter_on_a_session_outside_the_chain_does_not_hang_the_root():
    tm, share, e1 = model(ONE_CHAIN, BUSY + [row("101"), row("202"), row("303", "404"), row("404")])
    assert tm.realtime_lock_root == "" and e1["objects"] == ("锁等待",) and share == 0.0


def test_only_part_of_the_waiters_on_the_chain_does_not_hang_the_root_and_keeps_the_old_share():
    """另有链外阻塞者:扩展后仍对不上总数,根不挂,占比也照旧只数根(与改前相同,这里是 0)。"""
    tm, share, e1 = model(ONE_CHAIN, BUSY + [row("101", "202"), row("202"), row("303", "404"), row("404")])
    assert tm.realtime_lock_root == "" and e1["objects"] == ("锁等待",)
    assert share == 0.0


def test_with_two_chains_nothing_is_merged_across_chains():
    two = chain(("101", [("202", "101")]), ("505", [("606", "505")]))
    tm, share, e1 = model(two, BUSY + [row("101", "202"), row("202"), row("505"), row("606", "505")])
    assert tm.realtime_lock_root == "" and share is None and e1["objects"] == ("锁等待",)


def test_a_longer_chain_counts_waiters_ending_at_any_member():
    """锁链 303→202→101;快照里 101 等 303、202 等 303:两条等待都终于链上的 303,算同一条链。"""
    longer = chain(("101", [("202", "101"), ("303", "202")]))
    tm, share, _ = model(longer, BUSY + [row("101", "303"), row("202", "303"), row("303")])
    assert tm.realtime_lock_root == "101" and abs(share - 100 * 2 / 51) < 1e-9


def test_chain_members_are_the_root_and_both_ends_of_every_edge():
    obs = ONE_CHAIN.root_sessions[0]
    assert pack._chain_members(obs) == {"101", "202"}
    assert pack._chain_members({"sessionid": "7"}) == {"7"}
