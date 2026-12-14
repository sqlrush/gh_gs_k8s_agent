"""Top SQL:topsql.top_sql(dbe_perf.statement,此刻)与 topsql.snap_statement(某个 WDR 快照时刻)。

数据:model/history_stmt.counters_at —— 每个 (语句, 节点, 执行用户) 一行自实例启动的累计(负载曲线积分 + 执行完的
明确会话 / 作业,与 State.sql_cum 同源)。两条脚本同一来源,所以「快照 e − 快照 b」与「此刻 − 快照」都对得上;
participant_counters 的 [节点, 用户, 次数, 耗时, 行数, CPU, IO] 五个计数与外层汇总逐项相等。
- top_sql 在本实例上算(dbe_perf.statement 是实例内存态,备库只有备库自己的只读语句);
  snap_statement 读快照表,备库上读到的是主库写的(wdr_state)。
- query 列:归一后的全文剥开头注释、压空白、截 80 字(model/history_text.short_query)。
- 排序表达式来自调用方白名单(skills/gaussdb-topsql 的 _SORT_COLS);认不出的按真库报列不存在。并列按编号排。
"""
from __future__ import annotations

import re
from typing import Callable, Dict, List

from ..model import history_stmt as hs
from ..model.history_text import short_query
from . import _util as u
from . import projector
from .wdr_common import SqlError, limit_of, round_half_up, wdr_state

_SUM_KEYS = ("calls", "elapsed_us", "rows", "cpu_us", "io_us", "blks_hit", "written")


def _aggregate(rows: List[hs.StmtCounter]) -> List[dict]:
    """GROUP BY unique_sql_id:各计数求和,用户唯一时给用户名,participant_counters 按 (节点, 用户) 排。"""
    out = []
    for sid, group in sorted(hs.by_sql(rows).items()):
        group = sorted(group, key=lambda c: (c.node, c.user))
        agg = {k: sum(c.written if k == "written" else c.get(k) for c in group) for k in _SUM_KEYS}
        agg["fetched"] = sum(c.fetched for c in group)
        users = {c.user for c in group}
        out.append(dict(agg, sid=sid, query=max(c.query for c in group),
                        user=next(iter(users)) if len(users) == 1 else None,
                        participants=hs.participants_json(group)))
    return out


def _row(a: dict) -> dict:
    calls = a["calls"]
    return {"unique_sql_id": str(a["sid"]), "query": short_query(a["query"]), "calls": calls,
            "total_sec": round_half_up(a["elapsed_us"] / 1e6, 2),
            "avg_ms": round_half_up(a["elapsed_us"] / calls / 1000.0, 2) if calls else None,
            "rows": a["rows"], "cpu_sec": round_half_up(a["cpu_us"] / 1e6, 2),
            "io_sec": round_half_up(a["io_us"] / 1e6, 2)}


_ORDER: Dict[str, Callable[[dict], float]] = {
    "total_elapse_time": lambda a: a["elapsed_us"],
    "total_elapse_time/nullif(n_calls,0)": lambda a: a["elapsed_us"] / a["calls"],
    "n_calls": lambda a: a["calls"],
    "n_blocks_hit+n_blocks_fetched": lambda a: a["blks_hit"] + a["fetched"],
    "n_returned_rows": lambda a: a["rows"],
    "cpu_time+data_io_time": lambda a: a["cpu_us"] + a["io_us"],
    "(cpu_time+data_io_time)/nullif(n_calls,0)": lambda a: (a["cpu_us"] + a["io_us"]) / a["calls"],
    "n_tuples_written": lambda a: a["written"],
    "cpu_time": lambda a: a["cpu_us"],
    "data_io_time": lambda a: a["io_us"],
}


def _sorter(order: str) -> Callable[[dict], tuple]:
    """ORDER BY 表达式 [ASC|DESC] → 排序键(并列按编号)。"""
    text = re.sub(r"\s+", " ", order or "").strip().lower()
    m = re.fullmatch(r"(.+?)(?: (asc|desc))?", text)
    expr = re.sub(r"\s+", "", m.group(1)) if m else ""
    fn = _ORDER.get(expr)
    if fn is None:
        raise SqlError('ERROR:  column "%s" does not exist' % (order or "").strip())
    sign = -1 if m.group(2) == "desc" else 1
    return lambda a: (sign * fn(a), a["sid"])


@projector("topsql.top_sql")
def top_sql(st, params):
    limit = limit_of(params, "limit", 20)
    key = _sorter(u.p_str(params, "order", "total_elapse_time DESC"))
    aggs = [a for a in _aggregate(list(hs.counters_at(st))) if a["calls"] > 0]
    rows = []
    for a in sorted(aggs, key=key)[:limit]:
        rows.append(dict(_row(a), rows_written=a["written"], user_name=a["user"],
                         participant_counters=a["participants"]))
    return rows


@projector("topsql.snap_statement")
def snap_statement(st, params):
    limit = limit_of(params, "limit", 200)
    ws = wdr_state(st)
    snap = ws.snapshot(u.p_int(params, "snap", -1))
    if snap is None:
        return []
    aggs = [a for a in _aggregate(list(hs.counters_at(ws, snap.t))) if a["calls"] > 0]
    aggs.sort(key=lambda a: (-a["elapsed_us"], a["sid"]))
    return [dict(_row(a), participant_counters=a["participants"]) for a in aggs[:limit]]
