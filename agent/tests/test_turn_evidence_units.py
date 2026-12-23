"""检索资格、候选集边界及一次采样的连接读数。"""
from types import SimpleNamespace

from common.evidence import pack
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.inspect import attention
from common.triage import conn_mix, pack as triage
from common.wl import supplement


def test_cutoff_explains_which_rows_can_be_missing():
    detail = supplement.rank_limit("adhoc.user_tables", 8)
    assert "8 行" in detail and "活元组" in detail and "降序" in detail
    assert "死元组" in detail and "漏" in detail and "不能代表全库" in detail
    assert "活元组" not in supplement.rank_limit("adhoc.table_sizes", 4)


def test_manual_checks_have_owners_even_when_platform_calls_are_disabled():
    note, = attention.from_state(None, {"unchecked": ["表的索引总量未核实"]})
    assert "权限管理员" in note and "DBA" in note and "索引总量" in note
    assert not attention.from_state(None, {})


def test_blocked_writes_collect_connection_context_alongside_lock_chain():
    defaults = dict(begin_snap=None, end_snap=None, base_begin_snap=None, base_end_snap=None,
                    begin_time="", end_time="")
    def tasks(q):
        return triage._build_triage_tasks(SimpleNamespace(), query_text=q, **defaults)[0]
    assert conn_mix.SCRIPT in tasks("更新卡住了，帮忙排查")
    assert conn_mix.SCRIPT not in tasks("查询版本号")


def test_trace_keeps_same_sample_and_skips_incomplete_or_unverified_counts():
    def replay(value=26, extra="", confirmed=True):
        it = EvidenceItem("E5", "triage.conn_mix",
                          "此刻客户端连接共 26 个（不含内核后台线程），连接使用率 52.0%（26 / max_connections = 50）"
                          + extra + "，按状态：活跃 3 个；按应用：客户端 26 个",
                          metric="connections_total", value=value, confirmed=confirmed)
        ledger = EvidenceLedger("L", "target", "sample", items=(it,))
        return pack.render_trace(pack.ConclusionPack.from_dict(pack.build_pack(ledger, "ok").to_dict()))
    text = replay()
    assert "26/50" in text and "客户端" in text and "未达" in text and "E5" in text
    assert "26/50" not in replay(22)
    assert "26/50" not in replay(extra="（取回的分组达到上限 100 组，合计可能偏少）")
    assert "26/50" not in replay(confirmed=False)
    assert "客户端" not in pack.render_trace(pack.ConclusionPack.from_dict({"ledger_id": "legacy"}))
