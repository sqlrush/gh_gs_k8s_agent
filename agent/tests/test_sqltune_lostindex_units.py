"""历史计划用过、现在索引目录里没有的索引(1.6.1 r2)。

起因:索引被删以后,变更记录里看不到它;这条语句删之前跑得快、没进执行历史,「计划变没变」比不出来,
可同一张表上别的语句的历史计划里还留着「Index Scan using <名> on <表>」。
钉住:只在 Trend 判出变慢起点、且知道本次涉及的表时才查;按清单文本挑同表的其他语句(最多 MAX_PEERS 条),
取它们的历史计划,和现在的索引清单比;Plan Changes 里点名,台账摘要里也带上;取不到只写说明。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
for _m in ("sqltrend", "sqltrendmd", "lostindex", "trendhint", "render", "ledgerfacts"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))
sys.path.insert(0, str(_ROOT))

import ledgerfacts as LF  # noqa: E402
import lostindex as L  # noqa: E402
import sqltrend as T  # noqa: E402
import sqltrendmd as TM  # noqa: E402
from common.grmp.registry import RegistryError  # noqa: E402

_OLD = ("Index Scan using idx_orders_user_created on orders  (cost=0.43..8.45 rows=3 width=8)\n"
        "  Index Cond: ((user_id = $1) AND (created_at >= $2))")
_NOW = "Index Scan using idx_orders_created on shop.orders o  (cost=0.43..9000.00 rows=3 width=8)"


def test_used_indexes_and_peer_selection():
    assert L.used_indexes(_OLD + "\n" + _NOW) == [("idx_orders_user_created", "orders"), ("idx_orders_created", "orders")]
    rows = [{"unique_sql_id": "11", "query": "SELECT * FROM shop.orders WHERE user_id = $1"},
            {"unique_sql_id": "12", "query": "SELECT * FROM shop.orders_archive WHERE id = $1"},   # 名字只是前缀,不算
            {"unique_sql_id": "13", "query": "update orders set status = $1 where id = $2"},
            {"unique_sql_id": "99", "query": "select * from orders"},                             # 就是这条自己
            {"unique_sql_id": "11", "query": "SELECT * FROM shop.orders WHERE user_id = $1"}]
    assert L.peers(rows, "99", ["orders"]) == ("11", "13")


def test_compare_reports_indexes_gone_from_the_catalog_latest_use_first():
    history = [("11", "2026-11-01 08:00", _OLD), ("13", "2026-11-01 09:00", _OLD), ("11", "2026-11-01 10:00", _NOW)]
    lost = L.compare(history, ["orders"], ["idx_orders_created", "orders_pkey"])
    assert lost == (L.LostIndex("idx_orders_user_created", "orders", "13", "2026-11-01 09:00"),)
    assert L.compare(history, ["orders"], ["IDX_ORDERS_USER_CREATED", "idx_orders_created"]) == ()
    assert L.compare(history, ["customers"], []) == ()


class _Runner:
    def __init__(self, data, missing=()):
        self.data, self.missing, self.calls = data, set(missing), []

    def run(self, script, values):
        self.calls.append((script, dict(values)))
        if script in self.missing:
            raise RegistryError("未注册脚本 %s" % script)
        value = self.data.get(script, [])
        return value(values) if callable(value) else value


def _snaps(levels):
    rows, calls, total = [], 0, 0.0
    for i, ms in enumerate([0.0] + list(levels)):
        if i:
            calls, total = calls + 100, total + 100 * ms
        day, hour = divmod(i, 24)
        rows.append({"snapshot_id": str(i), "snap_ts": "2026-11-%02d %02d:00:05" % (1 + day, hour),
                     "calls": str(calls), "total_us": str(int(total * 1000))})
    return rows


def _history(values):
    if values["sid"] == 11:
        return [{"hour": "2026-11-01 08:00:00", "runs": "2", "avg_ms": "1", "max_ms": "2", "plan_sig": "a",
                 "query_plan": _OLD}]
    return []


_LIST = [{"unique_sql_id": "11", "query": "SELECT * FROM shop.orders WHERE user_id = $1"}]


def test_collect_looks_for_lost_indexes_only_after_a_slowdown():
    data = {T.TREND_SCRIPT: _snaps([2.0] * 30 + [200.0] * 3), L.LIST_SCRIPT: _LIST, T.HISTORY_SCRIPT: _history}
    runner = _Runner(data)
    r = T.collect(runner, "99", tables=("orders",), index_names=("idx_orders_created",))
    assert r.jump is not None and [x.name for x in r.lost] == ["idx_orders_user_created"]
    out = TM.plan_section(r)
    assert "**历史计划用过、现在索引目录里没有的索引**" in out
    assert "idx_orders_user_created(表 orders;语句 11 在 2026-11-01 08:00 的计划里用过)" in out
    assert "CREATE INDEX CONCURRENTLY" in out and "人工执行" in out
    assert "idx_orders_user_created" in LF.with_facts("本次语句 x。估算执行计划:y。已核对索引目录:z", type("TR", (), {"trend": r})())
    steady = _Runner({**data, T.TREND_SCRIPT: _snaps([2.0] * 40)})
    assert T.collect(steady, "99", tables=("orders",)).lost == ()
    assert not any(script == L.LIST_SCRIPT for script, _v in steady.calls)            # 没变慢就不查
    assert not any(s == L.LIST_SCRIPT for s, _v in _Runner(data).calls)


def test_list_failure_only_becomes_a_note():
    data = {T.TREND_SCRIPT: _snaps([2.0] * 30 + [200.0] * 3), T.HISTORY_SCRIPT: _history}
    r = T.collect(_Runner(data, missing={L.LIST_SCRIPT}), "99", tables=("orders",), index_names=())
    assert r.lost == () and r.lost_note.startswith("同表其他语句的历史计划暂不可得(未注册脚本")
    assert "> 同表其他语句的历史计划暂不可得" in TM.plan_section(r)
