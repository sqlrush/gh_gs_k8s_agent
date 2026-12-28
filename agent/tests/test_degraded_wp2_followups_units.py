"""截止收尾的兜底正文与 WP2 同一口径(v1.7.7,evidence/degraded.py):
  · 给用户看的时点按库钟写(db_clock_text):带时区的容器钟换不成库钟点时不写时刻,库钟点照写;
  · 缺口里点到、本问题检索已命中可执行条目(或参数变化还没取)时写「可用 … 补查」(probe_first.annotate);
  · 外键列序核对行自带的「可用性未核实」:台账里已有失效索引读数时写读数本身(gap_audit 的核对),不写台账编号。"""
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.renderer import render_degraded_inconclusive
from common.skillrecord import index_order

NOW = {"mode": "now", "begin": "now", "end": "now"}
WLC02 = ("orderdb（10.0.0.9，postgres 库）上按 trade_no 查 acct.t_trade 的接口从今天上午开始变得很慢。"
         "上午 DBA 做过分区维护，把 2024 年的老分区删掉了。")
FOUND = {"id": "8021", "name": "adhoc.part_global_index", "verdict": "direct", "owner_skill": "",
         "how": "run --id 8021 --param schema_name=acct", "need": "分区表全局索引与可用性 pg_index indisusable acct.t_trade"}


def _sample(ts="2026-12-25 09:00:00"):
    return EvidenceItem("E1", "triage.time_model", "本次前台采样：活跃会话 12 个，等锁会话 0 个",
                        metric="active_sessions", value=12, ts=ts)


def _ledger(query, *items, found=()):
    return EvidenceLedger("L1", "10.0.0.9__postgres", "", items=items, eval_window=NOW, query_text=query, wl_found=found)


def test_unchecked_gap_names_the_entry_the_search_already_found():
    text = render_degraded_inconclusive(_ledger(WLC02, _sample(), found=(FOUND,)), ())
    head = text.split("**下一步**")[0]
    # v1.7.8:只差的那一项写成「还差「…」这一项读数」(closeout.unchecked_sentence)
    assert "还差「分区表全局索引的可用标志（acct.t_trade）」这一项读数（可用 #8021 补查）" in head, text


def test_without_a_found_entry_the_gap_is_left_as_it_was():
    text = render_degraded_inconclusive(_ledger(WLC02, _sample()), ())
    assert "这一项读数" in text and "补查）" not in text.split("**下一步**")[0], text


def test_container_clock_stamps_are_not_written_but_database_clock_stamps_are():
    row = EvidenceItem("E7", "record:gaussdb-health", "此刻，连接：库 shop 的 连接数 = 480", metric="连接数", value=480,
                       objects=("库 shop",), category="连接", ts="2026-12-25T01:01:02+00:00")
    text = render_degraded_inconclusive(_ledger("应用报连接不够用，连接数是不是满了", row), ())
    line = next(ln for ln in text.splitlines() if "480" in ln)
    assert "01:01:02" not in line and "+00:00" not in line, "换不成库钟点的容器钟不写进正文:" + line
    naive = EvidenceItem("E7", "record:gaussdb-health", "此刻，连接：库 shop 的 连接数 = 480", metric="连接数", value=480,
                         objects=("库 shop",), category="连接", ts="2026-12-25 09:01:02")
    text = render_degraded_inconclusive(_ledger("应用报连接不够用，连接数是不是满了", naive), ())
    assert "2026-12-25 09:01:02" in next(ln for ln in text.splitlines() if "480" in ln)


def _fk_row(value):
    return EvidenceItem("E7", "record:gaussdb-whitelist run", "条目 #8021列序核对：" + value, metric=index_order.METRIC,
                        value=value, objects=("t_order", "fk_ord_c01"), confirmed=False, ts="2026-12-25 01:20:00")


FK = "trade.t_order.fk_ord_c01 (cust_id) 引用 acct.t_customer，ix_ord_cust_time 前导匹配，可用性未核实"
INVALID_ZERO = EvidenceItem("E17", "record:gaussdb-health", "Schema / Objects 概况：未使用的索引 0、失效索引 0、统计不足的表 0",
                            metric="Schema / Objects 概况", ts="2026-12-25 01:21:14")


def test_foreign_key_rows_carry_the_invalid_index_reading_instead_of_unverified():
    query = "删 acct.t_customer 的注销客户很慢，2000 个要删十几分钟"
    text = render_degraded_inconclusive(_ledger(query, _sample(), _fk_row(FK), INVALID_ZERO), ())
    assert "ix_ord_cust_time 前导匹配" in text, text
    assert "可用性未核实" not in text and "失效索引 0 个" in text and "E17" not in text, text
    alone = render_degraded_inconclusive(_ledger(query, _sample(), _fk_row(FK)), ())
    assert "可用性未核实" in alone, "没有失效索引读数时照旧"
