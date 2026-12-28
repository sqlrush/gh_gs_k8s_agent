"""白名单申请的有界检查(v1.7.7 第 15 轮,common/wl/propose_check._bounded):FROM 里每一项都只出一行时不必加 LIMIT。

现场(第 14 轮 H-WLC-01-gold FRDdXrG 第 5 步):申请读「序列 s CROSS JOIN (对表的整体聚合) t」,结果只有一行,
有界检查只认主查询自己的整体聚合 / 没有 FROM / LIMIT,退回「输出要有界：加 LIMIT {{limit}}」,
模型下一步只加了 LIMIT {{limit}} 和一个 limit 参数重交,白白多一轮。夹具:fixtures/v177/r15_wl/frddxrg_propose.json。
反例:连的是普通表、子查询不是整体聚合、按组聚合、名字不像序列或读了序列没有的列、选择列表里有集合返回函数、
FULL JOIN、子查询是合并查询,都还要 LIMIT。
"""
import json
import pathlib
import time

import pytest

from common.evidence import save_ledger
from common.evidence.ledger import EvidenceLedger
from common.wl import proposals, sqlparse
from common.wl.propose_check import _bounded
from test_v177_skill_commands_contract_units import INSTANCE, _api_session, _propose, _proposes_left

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "r15_wl"
FRDDXRG = json.loads((FIXTURES / "frddxrg_propose.json").read_text(encoding="utf-8"))["propose"]
UNBOUNDED = "输出要有界"


def _check(sql):
    return _bounded(sqlparse.parse(sql))


def test_sequence_cross_join_whole_aggregate_from_frddxrg_needs_no_limit():
    parsed = sqlparse.parse(FRDDXRG["sql"])
    assert parsed.ok and parsed.joined and not parsed.limited and not parsed.whole_aggregate, parsed
    assert _bounded(parsed) is None


@pytest.mark.parametrize("sql", [
    "SELECT last_value, is_called FROM acct.seq_voucher_id",
    "SELECT s.last_value, s.is_called, s.increment_by FROM acct.t_voucher_voucher_id_seq AS s",
    "SELECT x.n FROM (SELECT count(*) AS n FROM acct.t_voucher) x",
    "SELECT a.n, b.m FROM (SELECT count(*) AS n FROM acct.t1) a, (SELECT max(id) AS m FROM acct.t2) b",
    "SELECT s.last_value, t.max_id FROM acct.seq_order s JOIN (SELECT max(order_id) AS max_id FROM acct.t_order) t ON true",
    "SELECT s.last_value, t.v FROM acct.seq_order s CROSS JOIN (SELECT v FROM acct.t_conf ORDER BY v LIMIT 1) t",
    "SELECT last_value, m FROM acct.seq_order s, LATERAL (SELECT max(order_id) FROM acct.t_order) AS t(m)",
    "SELECT s.last_value, (SELECT count(*) FROM acct.t_order o WHERE o.amount > 0) AS n FROM acct.seq_order s",
])
def test_every_from_item_yielding_one_row_needs_no_limit(sql):
    assert _check(sql) is None, sql


@pytest.mark.parametrize("sql", [
    "SELECT s.last_value, t.voucher_id FROM acct.seq_voucher_id s CROSS JOIN acct.t_voucher t",
    "SELECT s.last_value, t.voucher_id FROM acct.seq_voucher_id s CROSS JOIN (SELECT voucher_id FROM acct.t_voucher) t",
    "SELECT s.last_value, t.status, t.n FROM acct.seq_voucher_id s "
    "CROSS JOIN (SELECT status, count(*) AS n FROM acct.t_voucher GROUP BY status) t",
    "SELECT h.last_value, h.is_called FROM app.t_hist h",
    "SELECT s.last_value, s.amount FROM acct.seq_voucher_id s",
    "SELECT generate_series(1, s.last_value) AS n FROM acct.seq_voucher_id s",
    "SELECT a.n, b.m FROM (SELECT count(*) AS n FROM acct.t1) a FULL JOIN (SELECT max(id) AS m FROM acct.t2) b ON false",
    "SELECT x.n FROM (SELECT count(*) AS n FROM acct.t1 UNION ALL SELECT count(*) FROM acct.t2) x",
    "SELECT x.n FROM (SELECT n FROM acct.t1 LIMIT 5) x",
    "SELECT f.n FROM generate_series(1, 10) AS f(n)",
    "SELECT s.last_value FROM acct.seq_voucher_id s UNION ALL SELECT voucher_id FROM acct.t_voucher",
    "SELECT last_value, amount FROM acct.seq_order s, LATERAL (SELECT max(order_id) FROM acct.t_order) AS t(m)",
    "SELECT s.last_value, o.amount FROM acct.seq_order s CROSS JOIN (SELECT max(order_id) AS m FROM acct.t_order) t",
    "SELECT c.last_value, c.is_called FROM pg_catalog.pg_seq_status c",
    "SELECT s.max_value FROM acct.seq_order s",
])
def test_multi_row_from_items_still_need_a_limit(sql):
    assert UNBOUNDED in (_check(sql) or ""), sql


def test_propose_with_session_accepts_the_frddxrg_sequence_check_without_limit(tmp_path, monkeypatch, capsys):
    """SKILL.md 原样写法:whitelist.py propose --session <句柄> --ledger <本轮台账> --json-stdin <<'JSON'(api 会话)。"""
    handle, _seen = _api_session(tmp_path, monkeypatch)
    path = str(save_ledger(EvidenceLedger("20261225-161259-3028537bb3b7", INSTANCE, "openGauss 5.0.3，PG 兼容，主库",
                                          query_text="新建凭证报 duplicate key value violates unique constraint",
                                          started_at=time.time() - 5)))
    before = _proposes_left(handle, path)
    code, out = _propose(monkeypatch, capsys, handle, path, FRDDXRG)
    assert code == 0 and out["status"] == "new", out
    assert not any(UNBOUNDED in p for p in out.get("problems", ())), out
    assert _proposes_left(handle, path) == before - 1 and len(proposals.select([])) == 1
