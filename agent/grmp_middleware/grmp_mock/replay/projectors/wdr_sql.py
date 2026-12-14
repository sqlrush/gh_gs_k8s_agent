"""WDR 窗口里的语句:wdr.top_sql、wdr.load_profile、wdr.plan_in_window。

- 快照里的语句累计(snap_summary_statement):model/history_stmt.counters_at(快照时刻)—— 与 dbe_perf.statement
  (topsql.top_sql、slowsql.slow_sql)同一来源,每个 (语句, 节点, 用户) 一行,只增不减;快照表在主库写,
  备库上读到的是主库的(wdr_state)。
- wdr.top_sql 照 SQL 的 CTE 逐步算:按 (sid, 节点, 用户) 配对两端 → 判断是否减少 → 按 sid 汇总 →
  window_status(end_only / partial_endpoints / counter_decreased / missing_elapsed / measured)→
  按 elapsed 是否为空分区取前 top。起始快照不存在时全部是 end_only;结束快照不存在时没有行。
- wdr.plan_in_window:statement_history 里 unique_query_id = sid、开始时刻在窗口内、计划非空的最近一条。
  计划正文暂由 model/history_plan.plan_text 兜底(计划模型归计划家族,接口对齐后改调)。
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from ..model import history_plan
from ..model import history_stmt as hs
from . import _util as u
from . import projector
from .wdr_common import limit_of, round_half_up, sec, snap_pair, time_param, wdr_state

_DELTA_KEYS = ("calls", "elapsed_us", "cpu_us", "sort_kb", "hash_kb", "fetched", "blks_hit")
_LATE_FINISH_S = 6 * 3600.0     # 窗口内开始、窗口后才结束的执行:往后多看这么久


def _snap_rows(ws, snap) -> Dict[Tuple[int, str, str], hs.StmtCounter]:
    if snap is None:
        return {}
    return {(c.sql_id, c.node, c.user): c for c in hs.counters_at(ws, snap.t)}


def _value(c: hs.StmtCounter, key: str) -> int:
    return c.fetched if key == "fetched" else c.get(key)


def _groups(b_rows, e_rows) -> Dict[int, List[dict]]:
    """endpoints + checked:每个 (sid, 节点, 用户) 一组。"""
    out: Dict[int, List[dict]] = {}
    for key in sorted(set(b_rows) | set(e_rows)):
        b, e = b_rows.get(key), e_rows.get(key)
        paired = b is not None and e is not None
        delta = {k: (_value(e, k) - _value(b, k)) if paired else None for k in _DELTA_KEYS}
        out.setdefault(key[0], []).append({
            "nb": int(b is not None), "ne": int(e is not None), "paired": paired,
            "query": e.query if e else None, "end_elapsed": e.get("elapsed_us") if e else None,
            "delta": delta, "decreased": any(v is not None and v < 0 for v in delta.values())})
    return out


def _sum_if_measured(groups: List[dict], fn) -> Optional[int]:
    """CASE WHEN bool_and(paired AND NOT decreased …) THEN sum(…) END。"""
    if all(g["paired"] and not g["decreased"] for g in groups):
        return sum(fn(g["delta"]) for g in groups)
    return None


def _total(sid: int, groups: List[dict]) -> dict:
    ends = [g["end_elapsed"] for g in groups if g["ne"]]
    phys = None
    if all(g["paired"] and not g["decreased"] and g["delta"]["fetched"] >= g["delta"]["blks_hit"] for g in groups):
        phys = sum(g["delta"]["fetched"] - g["delta"]["blks_hit"] for g in groups)
    return {"sid": sid, "query": max((g["query"] for g in groups if g["query"] is not None), default=None),
            "begin_groups": sum(g["nb"] for g in groups), "end_groups": sum(g["ne"] for g in groups),
            "paired_groups": sum(1 for g in groups if g["paired"]),
            "complete": all(g["paired"] for g in groups), "decreased": any(g["decreased"] for g in groups),
            "end_elapsed_us": sum(ends) if ends else None,
            "calls": _sum_if_measured(groups, lambda d: d["calls"]),
            "elapsed_us": _sum_if_measured(groups, lambda d: d["elapsed_us"]),
            "cpu_us": _sum_if_measured(groups, lambda d: d["cpu_us"]),
            "spill_kb": _sum_if_measured(groups, lambda d: d["sort_kb"] + d["hash_kb"]), "phys_blocks": phys}


def _status(t: dict) -> str:
    if t["begin_groups"] == 0:
        return "end_only"
    if not t["complete"]:
        return "partial_endpoints"
    if t["decreased"]:
        return "counter_decreased"
    return "missing_elapsed" if t["elapsed_us"] is None else "measured"


def _order_key(r: dict):
    """ORDER BY elapsed_us DESC NULLS LAST, sid。"""
    return (r["elapsed_us"] is None, -(r["elapsed_us"] or 0), r["sid"])


@projector("wdr.top_sql")
def top_sql(st, params):
    top = limit_of(params, "top", 20)
    b, e = snap_pair(st, "b", "e", params)
    ws = wdr_state(st)
    totals = [_total(sid, g) for sid, g in _groups(_snap_rows(ws, b), _snap_rows(ws, e)).items()]
    ranked = [t for t in totals if t["end_groups"] > 0 and (t["elapsed_us"] is None or t["elapsed_us"] > 0)]
    kept: List[dict] = []
    for is_null in (False, True):
        part = sorted((t for t in ranked if (t["elapsed_us"] is None) == is_null), key=_order_key)
        kept.extend(part[:top])
    cols = ("sid", "query", "calls", "elapsed_us", "cpu_us", "spill_kb", "phys_blocks")
    rows = [dict({k: t[k] for k in cols}, window_status=_status(t), begin_groups=t["begin_groups"],
                 end_groups=t["end_groups"], paired_groups=t["paired_groups"], end_elapsed_us=t["end_elapsed_us"])
            for t in kept]
    return sorted(rows, key=_order_key)


@projector("wdr.load_profile")
def load_profile(st, params):
    """按 sid 汇总后内连接:两端都有的语句才计入;结束快照或起始快照不在时一行 0。"""
    b, e = snap_pair(st, "b", "e", params)
    if b is None or e is None:
        return [{"db_time_us": 0, "cpu_time_us": 0}]
    ws = wdr_state(st)
    sums = []
    for snap in (b, e):
        acc: Dict[int, List[int]] = {}
        for c in hs.counters_at(ws, snap.t):
            cur = acc.setdefault(c.sql_id, [0, 0])
            cur[0] += c.get("elapsed_us")
            cur[1] += c.get("cpu_us")
        sums.append(acc)
    common = set(sums[0]) & set(sums[1])
    return [{"db_time_us": sum(sums[1][s][0] - sums[0][s][0] for s in common),
             "cpu_time_us": sum(sums[1][s][1] - sums[0][s][1] for s in common)}]


@projector("wdr.plan_in_window")
def plan_in_window(st, params):
    sid = u.p_int(params, "sid", 0)
    a, b = time_param(st, params, "begin_time"), time_param(st, params, "end_time")
    if b < a:
        return []
    recs = [r for r in st.statement_history(a, b + _LATE_FINISH_S)
            if a <= r.start <= b and hs.record_id(r) == sid]
    for rec in sorted(recs, key=lambda r: (-r.start, r.pid)):
        plan = history_plan.plan_text(st, rec)
        if plan:
            return [{"start_time": sec(st, rec.start), "db_time_ms": round_half_up(int(rec.duration_ms * 1000) / 1000.0, 1),
                     "n_returned_rows": int(rec.rows), "query_plan": plan}]
    return []
