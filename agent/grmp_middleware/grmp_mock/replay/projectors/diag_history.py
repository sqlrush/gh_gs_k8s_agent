"""诊断家族里读历史的四条:diag.asp_app_series、diag.sql_baseline_compare、diag.sql_plan_drift、diag.wdr_wait_series。

- asp_app_series:落表的活跃会话采样(gs_asp)按分钟、按应用计数(model/history_asp,每个样本取 realtime_asp.asp_counts,
  全库唯一口径)。gs_asp 在主库写、复制到备库,备库上读到的是主库的(wdr_state)。
- sql_baseline_compare:两个快照窗的语句增量对比,照 SQL 的 FULL OUTER JOIN 与 cur_valid / base_valid 逐项算;
  快照里的语句累计取 model/history_stmt.counters_at(与 wdr.top_sql、topsql 同源)。snap_db_time 取与
  total_elapse_time 相同的值(语句的 DB time 即其执行耗时,待核实)。
- sql_plan_drift:statement_history 里开始时刻在时段内的执行(State.statement_history),计划签名同 SQL 的
  md5(regexp_replace(…))(model/history_text.plan_signature),计划正文暂由 model/history_plan 兜底。
- wdr_wait_series:每个快照时刻四类等待的累计(model/history_inst.wait_classes),只增不减。
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from ..model import history_asp as ha
from ..model import history_inst as hi
from ..model import history_plan
from ..model import history_stmt as hs
from ..model.history_text import normalize_query, plan_signature
from . import _util as u
from . import projector
from .wdr_common import limit_of, round_half_up, sec, time_param, wdr_state

_LATE_FINISH_S = 6 * 3600.0


@projector("diag.asp_app_series")
def asp_app_series(st, params):
    a, b = time_param(st, params, "begin_time"), time_param(st, params, "end_time")
    db = u.p_str(params, "datname") or None
    limit = limit_of(params, "limit", 1000)
    ws = wdr_state(st)
    rows = []
    for minute, points, apps in ha.minute_series(ws, a, b, db):
        items = sorted(apps.items(), key=lambda x: (-x[1], x[0])) or [("", 0)]
        for app, cnt in items:
            rows.append({"minute_ts": sec(st, minute), "app_name": app, "sample_rows": cnt, "sample_points": points,
                         "avg_active": round_half_up(cnt / points, 2)})
            if len(rows) >= limit:
                return rows
    return rows


# -- 基线对比 -------------------------------------------------------------------------

def _window_groups(ws, b_id: int, e_id: int) -> Dict[Tuple[int, str, str], dict]:
    """cur CTE 的一个窗:每个 (sid, 用户, 节点) 一组。快照不存在就没有那一端的行。"""
    ends = []
    for snap_id in (b_id, e_id):
        snap = ws.snapshot(snap_id)
        ends.append({(c.sql_id, c.user, c.node): c for c in hs.counters_at(ws, snap.t)} if snap else {})
    out = {}
    for key in set(ends[0]) | set(ends[1]):
        b, e = ends[0].get(key), ends[1].get(key)
        diff = (lambda k: e.get(k) - b.get(k)) if (b and e) else (lambda k: None)  # noqa: E731
        out[key] = {"complete": bool(b and e), "calls": diff("calls"), "db_us": diff("elapsed_us"),
                    "cpu_us": diff("cpu_us"), "io_us": diff("io_us"),
                    "query": e.query[:120] if e else None}
    return out


def _ok(*vals) -> bool:
    return all(v is not None for v in vals)


def _sum(vals) -> Optional[int]:
    vals = [v for v in vals if v is not None]
    return sum(vals) if vals else None


def _sid_total(pairs: List[Tuple[Optional[dict], Optional[dict]]]) -> dict:
    cs = [c for c, _b in pairs if c is not None]
    bs = [b for _c, b in pairs if b is not None]
    cur_valid = all(c["complete"] and _ok(c["calls"], c["db_us"]) and c["calls"] >= 0 and c["db_us"] >= 0 for c in cs)
    base_valid = all(c is not None and b is not None and b["complete"] and _ok(b["calls"], b["db_us"])
                     and b["calls"] >= 0 and b["db_us"] >= 0 and (b["calls"] > 0 or b["db_us"] == 0) for c, b in pairs)
    part = lambda k: _sum(c[k] for c in cs) if all(_ok(c[k]) and c[k] >= 0 for c in cs) else None  # noqa: E731
    return {"user": max((c["user"] for c in cs), default=None), "cur_calls": _sum(c["calls"] for c in cs),
            "cur_us": _sum(c["db_us"] for c in cs), "cur_valid": cur_valid, "base_valid": base_valid,
            "base_calls": _sum(b["calls"] for b in bs), "base_us": _sum(b["db_us"] for b in bs),
            "cpu_us": part("cpu_us"), "io_us": part("io_us"),
            "query": max((c["query"] for c in cs if c["query"] is not None), default=None)}


def _ms(us: Optional[float]) -> Optional[float]:
    return None if us is None else round_half_up(us / 1000.0, 2)


def _compare_row(sid: int, t: dict) -> dict:
    bv = t["base_valid"]
    base_avg = (round_half_up(t["base_us"] / 1000.0 / t["base_calls"], 2) if bv and t["base_calls"] else None)
    return {"sql_id": sid, "user_name": t["user"], "cur_calls": t["cur_calls"],
            "base_calls": t["base_calls"] if bv else None, "cur_db_ms": _ms(t["cur_us"]),
            "base_db_ms": _ms(t["base_us"]) if bv else None,
            "delta_db_ms": _ms(t["cur_us"] - t["base_us"]) if bv else None,
            "cur_avg_ms": round_half_up(t["cur_us"] / 1000.0 / t["cur_calls"], 2),
            "base_avg_ms": base_avg, "cur_cpu_ms": _ms(t["cpu_us"]), "cur_io_ms": _ms(t["io_us"]),
            "is_new_sql": (1 if t["base_calls"] == 0 else 0) if bv else None, "query_sample": t["query"]}


@projector("diag.sql_baseline_compare")
def sql_baseline_compare(st, params):
    limit = limit_of(params, "limit", 50)
    ws = wdr_state(st)
    cur = _window_groups(ws, u.p_int(params, "cur_b", -1), u.p_int(params, "cur_e", -1))
    base = _window_groups(ws, u.p_int(params, "base_b", -1), u.p_int(params, "base_e", -1))
    pairs: Dict[int, List[Tuple[Optional[dict], Optional[dict]]]] = {}
    for key in set(cur) | set(base):           # FULL OUTER JOIN ON sid, 用户, 节点
        c = dict(cur[key], user=key[1]) if key in cur else None
        pairs.setdefault(key[0], []).append((c, base.get(key)))
    rows = []
    for sid, ps in pairs.items():
        t = _sid_total(ps)
        if t["cur_valid"] and (t["cur_us"] or 0) > 0 and (t["cur_calls"] or 0) > 0:
            rows.append(_compare_row(sid, t))
    rows.sort(key=lambda r: (r["delta_db_ms"] is None, -(r["delta_db_ms"] or 0), -r["cur_db_ms"], r["sql_id"]))
    return rows[:limit]


# -- 计划跳变 -------------------------------------------------------------------------

def _drift_row(st, sid: int, recs: list) -> Optional[dict]:
    db = [int(r.duration_ms * 1000) for r in recs]
    sigs = {s for s in (plan_signature(history_plan.plan_text(st, r)) for r in recs) if s is not None}
    lo, hi_ = min(db), max(db)
    if not (len(sigs) > 1 or (hi_ > 500000 and hi_ > max(lo, 1000) * 5)):
        return None
    starts = [r.start for r in recs]
    return {"unique_query_id": sid, "exec_cnt": len(recs), "distinct_plans": len(sigs),
            "min_ms": round_half_up(lo / 1000.0, 2), "avg_ms": round_half_up(sum(db) / len(db) / 1000.0, 2),
            "max_ms": round_half_up(hi_ / 1000.0, 2), "total_ms": round_half_up(sum(db) / 1000.0, 2),
            "cpu_ms": round_half_up(sum(int(r.cpu_ms * 1000) for r in recs) / 1000.0, 2),
            "lock_ms": round_half_up(sum(int(r.lock_ms * 1000) for r in recs) / 1000.0, 2),
            "first_seen": sec(st, min(starts)), "last_seen": sec(st, max(starts)),
            "query_sample": min(normalize_query(r.text) for r in recs)[:120]}


@projector("diag.sql_plan_drift")
def sql_plan_drift(st, params):
    a, b = time_param(st, params, "begin_time"), time_param(st, params, "end_time")
    limit = limit_of(params, "limit", 50)
    groups: Dict[int, list] = {}
    for rec in st.statement_history(a, b + _LATE_FINISH_S):
        sid = hs.record_id(rec)
        if a <= rec.start <= b and sid != 0:
            groups.setdefault(sid, []).append(rec)
    rows = [r for r in (_drift_row(st, sid, recs) for sid, recs in groups.items()) if r is not None]
    rows.sort(key=lambda r: (-r["total_ms"], r["unique_query_id"]))
    return rows[:limit]


# -- 等待走势 -------------------------------------------------------------------------

@projector("diag.wdr_wait_series")
def wdr_wait_series(st, params):
    lo, hi_ = u.p_int(params, "begin_snap", 0), u.p_int(params, "end_snap", -1)
    ws = wdr_state(st)
    rows = []
    for snap in sorted((s for s in ws.snapshots() if lo <= s.id <= hi_), key=lambda s: s.id):
        per = sorted(hi.wait_classes(ws, snap.t).items(), key=lambda x: (-x[1][1], x[0]))
        for cls, (cnt, us) in per:
            rows.append({"snapshot_id": snap.id, "start_ts": sec(st, snap.t), "wait_type": cls,
                         "total_wait_us": us, "wait_cnt": cnt})
    return rows[:1000]
