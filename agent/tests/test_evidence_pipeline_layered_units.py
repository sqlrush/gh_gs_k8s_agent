"""Batch 4 端到端分层报告管线单测：

1. skillrecord.whitelist 宽表防丢数（52 列 adhoc.stmt_history_window 与 30 列 adhoc.asp_window）；
2. explain JSON -> skillrecord.explain -> skillrec.record（默认 & --dims 计划节点）->
   prepare_submission -> renderer.render_writing_views 全链路（3795808743 真回放，仅引头条 ID）：
   - trusted[0] 包含已核实逐次执行表（3 个微秒级时刻 .613784/.586279/.554054）与关键算子表
     （loops=150、Index Cond、Filter、1.035..1.280）；
   - customers 不进「### 正文禁提」；
   - writing_receipt.sections_from() SHA-256 校验通过且总输出远小于 STDOUT_BUDGET_BYTES；
   - inconclusive 不丢已核实 SQL 明细表；inspect 巡检档 100% 不受影响；
3. ConclusionPack.ranked_sqls 持久化与旧版 JSON 向后兼容；
4. triage/pack.py 默认保留 Top 5 业务 SQL，WDR 默认 ranking_sql_ids 扩展至 Top 5。
"""
from __future__ import annotations

import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from common import plankind, skillrecord, sql_execution as se  # noqa: E402
from common.evidence import (  # noqa: E402
    ConclusionPack,
    EvidenceItem,
    EvidenceLedger,
    build_pack,
    prepare_submission,
    renderer,
    report_sections,
    skillrec,
    writing_receipt,
)
from common.evidence.schema import StructuredJudgment  # noqa: E402
from common.triage import pack as triage_pack  # noqa: E402
from common.triage.sql_delta import SqlDeltaItem  # noqa: E402
from common.triage.time_model import TimeModelSummary  # noqa: E402
from common.triage.waiter_digest import STDOUT_BUDGET_BYTES  # noqa: E402


# ---------------------------------------------------------------------------
# 1. skillrecord.whitelist: 52-column statement_history & 30-column gs_asp
# ---------------------------------------------------------------------------

STMT_HISTORY_52_COLS = [
    "db_name", "schema_name", "origin_node", "user_name", "application_name", "client_addr", "client_port",
    "unique_query_id", "debug_query_id", "query", "start_time", "finish_time", "slow_sql_threshold", "transaction_id",
    "thread_id", "session_id", "n_soft_parse", "n_hard_parse", "query_plan", "n_returned_rows", "n_tuples_fetched",
    "n_tuples_returned", "n_tuples_inserted", "n_tuples_updated", "n_tuples_deleted", "n_blocks_fetched", "n_blocks_hit",
    "db_time", "cpu_time", "execution_time", "parse_time", "plan_time", "rewrite_time", "pl_execution_time",
    "pl_compilation_time", "data_io_time", "net_send_info", "net_recv_info", "net_stream_send_info",
    "net_stream_recv_info", "lock_count", "lock_time", "lock_wait_count", "lock_wait_time", "lock_max_count",
    "lwlock_count", "lwlock_wait_count", "lwlock_time", "lwlock_wait_time", "is_slow_sql", "trace_id", "advise",
]

GS_ASP_30_COLS = [
    "sampleid", "sample_time", "need_flush_sample", "databaseid", "thread_id", "sessionid", "start_time", "event",
    "lwtid", "psessionid", "tlevel", "smpid", "userid", "application_name", "client_addr", "client_hostname",
    "client_port", "query_id", "unique_query_id", "user_id", "cn_id", "unique_query", "locktag", "lockmode",
    "block_sessionid", "wait_status", "global_sessionid", "xact_start_time", "query_start_time", "state",
]


def test_whitelist_statement_history_52_columns_preserves_core_metrics_and_microseconds():
    row = {
        "db_name": "coredb", "schema_name": "core", "origin_node": "dn_6001", "user_name": "app_pay",
        "application_name": "pay-svc", "client_addr": "10.22.33.44", "client_port": "51822",
        "unique_query_id": "81005201", "debug_query_id": "72057594037999111",
        "query": "UPDATE core.orders SET status = $1 WHERE id = $2",
        "start_time": "2026-12-08 11:30:23.613784", "finish_time": "2026-12-08 11:30:31.853784",
        "slow_sql_threshold": "1000", "transaction_id": "987654321", "thread_id": "140123456789",
        "session_id": "70001", "n_soft_parse": "1", "n_hard_parse": "0", "query_plan": "",
        "n_returned_rows": "1", "n_tuples_fetched": "1", "n_tuples_returned": "1",
        "n_tuples_inserted": "0", "n_tuples_updated": "1", "n_tuples_deleted": "0",
        "n_blocks_fetched": "24", "n_blocks_hit": "22",
        "db_time": "8240000", "cpu_time": "12000", "execution_time": "8238000",
        "parse_time": "150", "plan_time": "320", "rewrite_time": "10", "pl_execution_time": "0",
        "pl_compilation_time": "0", "data_io_time": "23000",
        "net_send_info": "", "net_recv_info": "", "net_stream_send_info": "", "net_stream_recv_info": "",
        "lock_count": "2", "lock_time": "8205000", "lock_wait_count": "1", "lock_wait_time": "8205000",
        "lock_max_count": "2", "lwlock_count": "0", "lwlock_wait_count": "0", "lwlock_time": "0",
        "lwlock_wait_time": "0", "is_slow_sql": "t", "trace_id": "", "advise": "",
    }
    assert len(STMT_HISTORY_52_COLS) == 52
    payload = {
        "entry": {"id": "adhoc.stmt_history_window", "name": "时段内语句执行历史明细", "origin": "adhoc"},
        "params": {"begin_time": "2026-12-08 11:25:00", "end_time": "2026-12-08 11:35:00", "limit": "50"},
        "exec_db": "postgres", "raw_rows": 1, "truncated": False, "local_sql": None,
        "columns": STMT_HISTORY_52_COLS, "rows": [[row[c] for c in STMT_HISTORY_52_COLS]],
        "row_count": 1, "saved_to": None, "fetched_at": "2026-12-08 11:36:00",
    }

    items = skillrecord.convert("gaussdb-whitelist", payload)
    assert len(items) <= skillrec.MAX_ITEMS
    by_metric = {it["metric"]: it for it in items}

    # 核心诊断指标全部保住，不被 session_id / transaction_id / thread_id / client_port 挤掉
    for metric, expected in (
        ("db_time", 8240000),
        ("cpu_time", 12000),
        ("data_io_time", 23000),
        ("lock_wait_time", 8205000),
        ("lwlock_wait_time", 0),
        ("n_blocks_fetched", 24),
        ("n_blocks_hit", 22),
        ("n_returned_rows", 1),
    ):
        assert metric in by_metric, f"missing metric {metric}; got {sorted(by_metric)}"
        assert by_metric[metric]["value"] == expected

    for id_col in ("session_id", "transaction_id", "thread_id", "debug_query_id"):
        assert id_col not in by_metric

    summary = by_metric["db_time"]["summary"]
    assert "2026-12-08 11:30:23.613784" in summary
    assert "2026-12-08 11:30:31.853784" in summary
    assert "is_slow_sql=t（是）" in summary
    assert "81005201" in by_metric["db_time"]["objects"]
    assert "10.22.33.44" not in summary


def test_whitelist_gs_asp_30_columns_preserves_blocker_lockmode_query_id_and_start_time():
    row = {
        "sampleid": "900101", "sample_time": "2026-11-20 10:00:04.000000", "need_flush_sample": "t",
        "databaseid": "16384", "thread_id": "14099887766", "sessionid": "70001",
        "start_time": "2026-11-20 09:50:00.000000", "event": "Lock:transactionid", "lwtid": "4421",
        "psessionid": "70000", "tlevel": "0", "smpid": "0", "userid": "16385",
        "application_name": "pay-svc", "client_addr": "10.99.88.77", "client_hostname": "node1",
        "client_port": "44321", "query_id": "72057594037999111", "unique_query_id": "81005201",
        "user_id": "16385", "cn_id": "0", "unique_query": "UPDATE core.orders SET status = $1 WHERE id = $2",
        "locktag": "transactionid:987654321", "lockmode": "ShareLock", "block_sessionid": "70008",
        "wait_status": "acquire lock", "global_sessionid": "dn_6001#70001",
        "xact_start_time": "2026-11-20 10:00:00.000000", "query_start_time": "2026-11-20 10:00:00.000000",
        "state": "active",
    }
    assert len(GS_ASP_30_COLS) == 30
    payload = {
        "entry": {"id": "adhoc.asp_window", "name": "时段内活跃会话采样明细", "origin": "adhoc"},
        "params": {"begin_time": "2026-11-20 09:59:00", "end_time": "2026-11-20 10:01:00", "limit": "50"},
        "exec_db": "postgres", "raw_rows": 1, "truncated": False, "local_sql": None,
        "columns": GS_ASP_30_COLS, "rows": [[row[c] for c in GS_ASP_30_COLS]],
        "row_count": 1, "saved_to": None, "fetched_at": "2026-11-20 10:02:00",
    }

    items = skillrecord.convert("gaussdb-whitelist", payload)
    assert len(items) == 2  # overview + 1 clean row item (no junk tlevel/client_port metrics)
    asp_item = items[1]
    summary = asp_item["summary"]
    for must in (
        "sessionid=70001",
        "unique_query_id=81005201",
        "event=Lock:transactionid",
        "block_sessionid=70008",
        "lockmode=ShareLock",
        "query_start_time=2026-11-20 10:00:00.000000",
        "sample_time=2026-11-20 10:00:04.000000",
    ):
        assert must in summary, (must, summary)
    assert "81005201" in asp_item["objects"]
    assert "10.99.88.77" not in summary


# ---------------------------------------------------------------------------
# 2. Full replay 3795808743: explain JSON -> skillrec.record -> renderer
# ---------------------------------------------------------------------------

REPLAY_PLAN_3795808743 = """Datanode Name: dn_6001
HashAggregate  (cost=1450.20..1452.70 rows=250 width=48) (actual time=38.120..38.490 rows=150 loops=1)
  Group By Key: o.acct_no
  ->  Nested Loop  (cost=0.72..1410.50 rows=150 width=40) (actual time=1.035..37.650 rows=150 loops=1)
        ->  Index Scan using idx_orders_acct on orders o  (cost=0.43..420.00 rows=150 width=24) (actual time=0.080..4.120 rows=150 loops=1)
              Index Cond: (o.acct_no = '62220001'::bpchar)
              Filter: (o.status = 'OPEN'::bpchar)
              Rows Removed by Filter: 18
        ->  Index Scan using idx_customers_id on customers c  (cost=0.29..6.50 rows=1 width=20) (actual time=1.035..1.280 rows=1 loops=150)
              Index Cond: (c.id = o.cust_id)
              Buffers: shared hit=612 read=14
Total runtime: 38.610 ms
"""


def _replay_explain_payload():
    sql = ("SELECT o.acct_no, sum(c.credit) FROM orders o JOIN customers c ON c.id = o.cust_id "
           "WHERE o.acct_no = '62220001' AND o.status = 'OPEN' GROUP BY o.acct_no")
    raw_rows = [
        {
            "db_name": "coredb", "schema_name": "core", "query": sql,
            "start_time": "2026-12-08 11:30:23.613784", "db_time_ms": "41.2", "elapsed_ms": "38.610",
            "n_returned_rows": "150", "query_plan": REPLAY_PLAN_3795808743,
        },
        {
            "db_name": "coredb", "schema_name": "core", "query": sql,
            "start_time": "2026-12-08 11:30:23.586279", "db_time_ms": "19.8", "elapsed_ms": "18.420",
            "n_returned_rows": "150", "query_plan": REPLAY_PLAN_3795808743.replace("38.490", "18.300"),
        },
        {
            "db_name": "coredb", "schema_name": "core", "query": sql,
            "start_time": "2026-12-08 11:30:23.554054", "db_time_ms": "12.1", "elapsed_ms": "11.050",
            "n_returned_rows": "150", "query_plan": REPLAY_PLAN_3795808743.replace("38.490", "10.900"),
        },
    ]
    bundle = se.select_executions(raw_rows, sql_id="3795808743", source="explain.plan_from_history")
    source = ("sql_id=3795808743;db=coredb;SQL 历史里记下的真实执行计划(statement_history.query_plan),"
              "2026-12-08 11:30:23.613784 那次执行,耗时 38.610 ms,数据库累计耗时 41.2 ms,返回 150 行")
    return {
        "sql": sql,
        "plan": REPLAY_PLAN_3795808743,
        "source": source,
        "analyzed": False,
        "notes": ["算子实际行数和耗时以节点的 actual 字段为准。"],
        "findings": [],
        "plan_nodes": [n.to_dict() for n in se.parse_plan_nodes(REPLAY_PLAN_3795808743)],
        "db_name": bundle.db_name,
        "executions": [e.to_dict() for e in bundle.executions],
        "detailed_plan_keys": list(bundle.detailed_plan_keys),
        "coverage": bundle.coverage.to_dict(),
        "gaps": list(bundle.gaps),
        **plankind.fields(plankind.ACTUAL_HISTORY),
    }


@pytest.mark.parametrize("dims", [(), ("计划节点",)])
def test_replay_3795808743_end_to_end_tables_exclusion_and_digest(dims):
    base_ledger = EvidenceLedger(
        ledger_id="L-3795808743",
        instance_key="prod-core",
        env_summary="GaussDB 505.2 主库",
        eval_window={"mode": "window", "begin": "2026-12-08 11:25:00", "end": "2026-12-08 11:35:00"},
        query_text="分析 SQL 3795808743 为什么在 11:30 耗时偏高",
    )
    cmd = skillrec.parse_command(["gaussdb-explain", "--sql-id", "3795808743"], skillrecord.supported())
    rec = skillrec.record(base_ledger, cmd, _replay_explain_payload(), skillrecord.convert, dims=dims)
    ledger = rec.ledger

    assert len(rec.added) <= skillrec.MAX_ITEMS
    # 精确微秒在 scope / summary 保留，而 ts 维持秒级精度
    kind_item = next(it for it in ledger.items if it.category == "执行计划" and it.metric == "计划性质")
    assert kind_item.ts == "2026-12-08 11:30:23"
    assert "2026-12-08 11:30:23.613784" in kind_item.summary

    # 只引用头条 ID（计划性质 + 耗时），不手动引用执行历史明细/关键算子/计划节点
    elapsed_item = next(it for it in ledger.items if it.category == "执行计划" and it.metric == "耗时(ms)")
    judgment = StructuredJudgment.from_dict({
        "status": "potential",
        "root_causes": [{
            "id": "RC1",
            "title": "语句 3795808743 在 11:30 执行耗时 38.610 ms（嵌套循环回表放大）",
            "primary_object": "3795808743",
            "evidence_ids": [kind_item.id, elapsed_item.id],
            "missing": "还差同时间段高耗时样本的锁等待与 IO 细分",
        }],
        "actions": [],
    })
    sub = prepare_submission(ledger, judgment)
    assert sub.result.ok, [v.detail for v in sub.result.violations]

    md, trusted = renderer.render_writing_views(ledger, sub)
    assert trusted and report_sections.SECTION_TITLE in trusted[0]

    # 逐次执行表保留全部 3 次微秒时刻
    for ts_frac in ("11:30:23.613784", "11:30:23.586279", "11:30:23.554054"):
        assert ts_frac in trusted[0], (ts_frac, trusted[0])

    # 关键算子表保留 loops=150、Index Cond、Filter、首..末耗时 1.035..1.280
    for token in ("150", "Index Cond:", "Filter:", "1.035..1.280", "customers", "orders"):
        assert token in trusted[0], (token, trusted[0])

    # customers 属于该 SQL 计划节点，绝不落入「正文禁提」
    excluded_block = md.partition("### 正文禁提")[2].partition("### 写作要求")[0]
    assert "customers" not in excluded_block
    assert "orders" not in excluded_block

    # 写作要求包含表格保留规则
    assert report_sections.TABLE_RULE in trusted[1]

    # 回执 SHA-256 校验通过，且总输出远小于 STDOUT_BUDGET_BYTES (30 KiB)
    receipt = renderer.writing_receipt(trusted, ledger, sub)
    assert writing_receipt.sections_from(md, receipt) == trusted
    assert renderer._output_bytes(md, trusted, sub, ledger) < STDOUT_BUDGET_BYTES


def test_inconclusive_preserves_verified_sql_tables_and_inspect_is_untouched():
    cmd = skillrec.parse_command(["gaussdb-explain", "--sql-id", "3795808743"], skillrecord.supported())
    diag_ledger = skillrec.record(
        EvidenceLedger(ledger_id="L-inc", instance_key="prod-core", env_summary="GaussDB 505.2 主库",
                       query_text="3795808743 为什么波动"),
        cmd, _replay_explain_payload(), skillrecord.convert,
    ).ledger
    inc_judgment = StructuredJudgment.from_dict({
        "status": "inconclusive",
        "inconclusive": {
            "confirmed_so_far": "已取得语句 3795808743 的 3 次历史执行与计划算子明细",
            "missing_evidence": "缺少高峰期 ASP 等待样本",
            "next_step": "补采目标窗口的 gs_asp 与 statement_history 细分耗时",
        },
    })
    sub = prepare_submission(diag_ledger, inc_judgment)
    assert sub.result.ok
    md, trusted = renderer.render_writing_views(diag_ledger, sub)
    assert report_sections.SECTION_TITLE in trusted[0]
    assert "11:30:23.613784" in trusted[0]
    assert "1.035..1.280" in trusted[0]
    assert report_sections.TABLE_RULE in trusted[1]
    assert writing_receipt.sections_from(md, renderer.writing_receipt(trusted, diag_ledger, sub)) == trusted

    # 巡检档 (is_inspect=True) 100% 不启用 report_sections
    inspect_ledger = EvidenceLedger(
        ledger_id="L-insp", instance_key="prod-core", env_summary="GaussDB 505.2 主库",
        items=diag_ledger.items, inspect={"mode": "daily", "deadline_s": 300},
    )
    lines, released = report_sections.build_sections(inspect_ledger, inc_judgment, set(inspect_ledger.measured_confirmed_ids()))
    assert lines == [] and released == set()


# ---------------------------------------------------------------------------
# 3. ConclusionPack ranked_sqls persistence & legacy backward compatibility
# ---------------------------------------------------------------------------

def test_conclusion_pack_persists_ranked_sqls_and_reads_legacy_packs():
    items = tuple(
        EvidenceItem(
            id=f"E{i}", source="triage.sql_delta", category="sql", metric="sql_window_total_ms",
            value=1000.0 * (6 - i), baseline=100.0,
            summary=f"语句 {9000 + i}：故障窗口累计耗时 {1000.0 * (6 - i)} ms",
            objects=(str(9000 + i), f"app.t_{i}"), confirmed=True, kind="measured",
        )
        for i in range(1, 6)
    )
    ledger = EvidenceLedger(ledger_id="L-rank", instance_key="k", env_summary="GaussDB 505.2", items=items)
    pack = build_pack(ledger, "rendered")

    assert len(pack.ranked_sqls) == 5
    assert [r["rank"] for r in pack.ranked_sqls] == [1, 2, 3, 4, 5]
    assert [r["sql_id"] for r in pack.ranked_sqls] == ["9001", "9002", "9003", "9004", "9005"]
    assert pack.ranked_sqls[2]["sql_id"] == "9003"
    assert pack.ranked_sqls[2]["source"] == "triage.sql_delta"
    assert pack.ranked_sqls[2]["value"] == 3000.0

    # Round-trip serialization
    restored = ConclusionPack.from_dict(pack.to_dict())
    assert restored.ranked_sqls == pack.ranked_sqls

    # Legacy JSON without ranked_sqls defaults to ()
    legacy = dict(pack.to_dict())
    legacy.pop("ranked_sqls", None)
    assert ConclusionPack.from_dict(legacy).ranked_sqls == ()


# ---------------------------------------------------------------------------
# 4. Default Top 5 expansion in triage/pack.py and WDR ranking_sql_ids
# ---------------------------------------------------------------------------

def test_triage_pack_keeps_top_5_business_sqls():
    sqls = [
        SqlDeltaItem(
            sql_id=f"700{i}", user_name="app_user", query_sample=f"SELECT * FROM app.t_{i}",
            cur_db_ms=1000.0 * (8 - i), base_db_ms=100.0, delta_db_ms=900.0 * (8 - i),
            delta_share_pct=15.0, cur_calls=100, base_calls=10, cur_avg_ms=10.0, base_avg_ms=10.0,
            calls_ratio=10.0, avg_time_ratio=1.0, is_new_sql=False,
            driver="calls_surge", is_maintenance=(i == 2),
        )
        for i in range(1, 8)
    ]
    recorded = []
    add = lambda source, category, summary, **kw: recorded.append((source, kw.get("objects")))
    triage_pack._add_sql_and_change_evidence(add, TimeModelSummary(), sqls, None, window=True)
    sql_ids = [objs[0] for src, objs in recorded if src == "triage.sql_delta"]
    # i=2 是 maintenance 被过滤，其余前 5 条业务 SQL 全部保留
    assert sql_ids == ["7001", "7003", "7004", "7005", "7006"]


def test_report_sections_top_n_ranking_table_when_relevant():
    items = tuple(
        EvidenceItem(
            id=f"E{i}", source="triage.sql_delta", category="sql", metric="sql_window_total_ms",
            value=1000.0 * (6 - i), baseline=100.0,
            summary=f"语句 {9000 + i}：故障窗口累计耗时 {1000.0 * (6 - i)} ms",
            objects=(str(9000 + i), f"app.t_{i}"), confirmed=True, kind="measured",
        )
        for i in range(1, 6)
    )
    ledger = EvidenceLedger(
        ledger_id="L-top5", instance_key="k", env_summary="GaussDB 505.2",
        query_text="查看故障窗口内 Top 5 重点 SQL 排行", items=items,
    )
    judgment = StructuredJudgment.from_dict({
        "status": "potential",
        "root_causes": [{
            "id": "RC1", "title": "语句 9001 累计耗时 5000 ms", "primary_object": "9001",
            "evidence_ids": ["E1"], "missing": "还差具体执行计划",
        }],
    })
    lines, released = report_sections.build_sections(ledger, judgment, {"E1"})
    text = "\n".join(lines)
    assert "Top N 重点 SQL 排行表" in text
    for sid in ("9001", "9002", "9003", "9004", "9005"):
        assert sid in text
    assert released == {"E1", "E2", "E3", "E4", "E5"}

