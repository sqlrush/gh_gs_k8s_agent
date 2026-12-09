"""首诊回看时段锁链:根阻塞者挡住的会话数按全部阻塞对算,不受链条数上限影响(v1.6.1)。

LCK-3 的回看里 1 个根挡住 1 个中间会话,中间会话又挡住 160 个链头。链只连前 MAX_CHAINS(50)条,
原先只数链上出现的会话,首诊证据写「挡住 51 个会话」,同一时段 lockwait 回看是 161。
"""
from common import histchain
from common.triage import history

BEGIN, END = "2026-12-08 10:40:00", "2026-12-08 10:55:00"
FIRST, LAST = "2026-12-08 10:44:00", "2026-12-08 10:54:00"
ROOT, MIDDLE = 140213876543232, 140213901234567
HEADS = 160


def _pair(waiter, holder, mode="RowExclusiveLock", query="UPDATE trade.t_order SET status = $1 WHERE order_id = $2"):
    return histchain.Pair(waiter=waiter, holder=holder, event="relation", mode=mode, lock_object="trade.t_order",
                          lock_decoded="relation trade.t_order", sql_id="2045893311", query=query, samples=61,
                          first=FIRST, last=LAST)


def _report():
    pairs = (_pair(MIDDLE, ROOT, mode="AccessExclusiveLock", query="ALTER TABLE trade.t_order ADD COLUMN memo text"),
             *(_pair(139600000000000 + i, MIDDLE) for i in range(HEADS)))
    chains = histchain.build_chains(pairs, 10.0)
    return histchain.HistReport(BEGIN, END, None, "", pairs, (), chains)


def test_blocked_count_uses_all_pairs_when_chains_are_capped():
    rep = _report()
    assert len(rep.chains) == histchain.MAX_CHAINS                        # 链确实被截到 50 条
    assert histchain.blocked_by_root(rep.chains)[ROOT] == histchain.MAX_CHAINS + 1   # 旧口径只数链上的 51 个
    (item,) = history.evidence(rep)
    assert item["metric"] == "historical_root_waiters" and item["value"] == HEADS + 1
    assert "该根直接或间接挡住 161 个会话" in item["summary"]
    assert item["value"] == rep.blocked()[ROOT]                           # 与 lockwait 回看同一口径


def test_short_chains_keep_the_same_count():
    pairs = (_pair(MIDDLE, ROOT), _pair(1001, MIDDLE), _pair(1002, MIDDLE))
    rep = histchain.HistReport(BEGIN, END, None, "", pairs, (), histchain.build_chains(pairs, 10.0))
    (item,) = history.evidence(rep)
    assert item["value"] == 3 == histchain.blocked_by_root(rep.chains)[ROOT]
