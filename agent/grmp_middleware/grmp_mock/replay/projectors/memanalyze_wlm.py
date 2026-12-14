"""memanalyze 家族 · 语句内存:资源监控四个视图、statement_history.used_memory、dbe_perf.statement 的排序 / 哈希。

- WLM 实时 / 历史 / 算子:model/memvac_wlm(实时视图就是此刻 pg_stat_activity 里在执行、代价达标的那批语句)。
- sql_mem_history:st.statement_history 近一天内开始的记录,used_memory 用记录的 mem_mb(没写的按 1–3 MB 估,
  每条记录固定);与 dbe_perf.statement_history 其他脚本看到的是同一批记录。
- sql_sort_hash:st.sqls 的累计(自实例启动,n_calls = st.sql_cum(calls));每次执行的排序 / 哈希量取
  memvac.sort_hash,其次取负载里的 sort_count / sort_spill / hash_count / hash_spill,再按 SQL 文本估(单位 KB)。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping

from .. import noise
from ..model import memvac_wlm as wlm
from ..model.memvac_cfg import of as cfg_of
from . import projector
from ._util import p_int

_DAY = 86400.0
_RE_GROUP = re.compile(r"\bGROUP\s+BY\b|\bDISTINCT\b", re.I)
_RE_ORDER = re.compile(r"\bORDER\s+BY\b", re.I)
_RE_JOIN = re.compile(r"\bJOIN\b", re.I)


def _sql_row(st, s: wlm.WlmStmt) -> Dict[str, Any]:
    return {"queryid": s.queryid, "query": s.query, "start_time": st.local(s.start), "duration": s.duration_ms(st.t),
            "estimate_memory": s.estimate_mb, "used_memory": None, "max_peak_memory": s.peak_mb,
            "average_peak_memory": s.peak_mb, "spill_info": "None"}


def _top(rows: List[Dict[str, Any]], key: str, limit: int) -> List[Dict[str, Any]]:
    return sorted(rows, key=lambda r: (-(r[key] or 0), r["queryid"]))[:max(0, limit)]


@projector("memanalyze.wlm_sql")
def wlm_sql(st, params):
    return _top([_sql_row(st, s) for s in wlm.running(st)], "max_peak_memory", p_int(params, "limit", 50))


@projector("memanalyze.wlm_sql_hist")
def wlm_sql_hist(st, params):
    return _top([_sql_row(st, s) for s in wlm.history(st)], "max_peak_memory", p_int(params, "limit", 50))


def _op_rows(st, stmts) -> List[Dict[str, Any]]:
    if not wlm.operator_level(st):
        return []
    out = []
    for s in stmts:
        for r in wlm.operators(st, s):
            out.append({**r, "estimate_memory": None, "memory_used": None, "spill_size": None})
    return out


@projector("memanalyze.wlm_operator")
def wlm_operator(st, params):
    return _top(_op_rows(st, wlm.running(st)), "max_peak_memory", p_int(params, "limit", 50))


@projector("memanalyze.wlm_operator_hist")
def wlm_operator_hist(st, params):
    return _top(_op_rows(st, wlm.history(st)), "max_peak_memory", p_int(params, "limit", 50))


# -- statement_history.used_memory -------------------------------------------------------

def _used_mb(st, rec) -> int:
    mem = float(rec.mem_mb or 0.0)
    if mem > 0:
        return max(1, int(round(mem)))
    return 1 + int(3 * noise.unit("stmt-mem", rec.sql_id, rec.pid, round(rec.start, 3)))


@projector("memanalyze.sql_mem_history")
def sql_mem_history(st, params):
    limit = p_int(params, "limit", 50)
    recs = [r for r in st.statement_history(st.t - _DAY, st.t) if r.start > st.t - _DAY]
    rows = [{"queryid": r.sql_id, "user_name": r.user, "start_time": st.local(r.start),
             "duration_ms": int(round(r.duration_ms)), "used_memory": _used_mb(st, r), "query": r.text[:300]} for r in recs]
    rows.sort(key=lambda x: (-x["used_memory"], x["start_time"]))
    return rows[:max(0, limit)]


# -- dbe_perf.statement 的排序 / 哈希 -----------------------------------------------------

def _guess_per_call(sql) -> Dict[str, float]:
    """按 SQL 文本估每次执行的排序 / 哈希(KB):带 LIMIT 的排序是 top-N 堆排序,很小。(待核实)"""
    text = sql.text
    out = {"sort_count": 0.0, "sort_kb": 0.0, "sort_spill_kb": 0.0, "hash_count": 0.0, "hash_kb": 0.0,
           "hash_spill_kb": 0.0}
    u = noise.unit("sorthash", sql.id)
    if _RE_ORDER.search(text):
        out["sort_count"] = 1.0
        out["sort_kb"] = (25.0 + 20.0 * u) if re.search(r"\bLIMIT\b", text, re.I) else (64.0 + 192.0 * u)
    if _RE_GROUP.search(text) or _RE_JOIN.search(text):
        out["hash_count"] = 1.0
        out["hash_kb"] = 32.0 + 96.0 * u
    return out


def _per_call(st, sql) -> Mapping[str, float]:
    cfg = cfg_of(st).sort_hash.get(sql.id)
    if cfg is not None:
        return {k: float(cfg.get(k, 0.0)) for k in ("sort_count", "sort_kb", "sort_spill_kb", "hash_count", "hash_kb",
                                                    "hash_spill_kb")}
    guess = _guess_per_call(sql)
    for key, spill in (("sort_count", "sort_spill"), ("hash_count", "hash_spill")):
        loaded = sql.per_call(st.t, key)
        if loaded > 0:
            guess[key] = loaded
            guess[key.replace("count", "spill_kb")] = sql.per_call(st.t, spill)
    return guess


def _sort_hash_row(st, sql) -> Dict[str, Any]:
    calls = int(round(st.sql_cum(sql, "calls")))
    pc = _per_call(st, sql)
    vals = {k: int(round(pc[k] * calls)) for k in pc}
    return {"unique_sql_id": str(sql.id), "user_name": sql.user, "n_calls": calls,
            "sort_count": vals["sort_count"], "sort_mem_used": vals["sort_kb"], "sort_spill_size": vals["sort_spill_kb"],
            "hash_count": vals["hash_count"], "hash_mem_used": vals["hash_kb"], "hash_spill_size": vals["hash_spill_kb"],
            "query": sql.text[:300]}


def _weight(r: Mapping[str, Any]) -> float:
    total = r["sort_mem_used"] + r["hash_mem_used"] + r["sort_spill_size"] + r["hash_spill_size"]
    return total / max(r["n_calls"], 1)


@projector("memanalyze.sql_sort_hash")
def sql_sort_hash(st, params):
    limit = p_int(params, "limit", 50)
    rows = [r for r in (_sort_hash_row(st, s) for s in st.sqls) if r["n_calls"] > 0 and _weight(r) > 0]
    rows.sort(key=lambda r: (-_weight(r), r["unique_sql_id"]))
    return rows[:max(0, limit)]
