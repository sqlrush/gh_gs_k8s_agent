"""vacuum 家族 · 表与库:死元组(pg_stat_user_tables)、膨胀估算的输入(pg_class + pg_stats)、
表级与库级冻结年龄、清理相关参数。

- 活 / 死元组、last_*、次数、reltuples / relpages、n_tup_*:一律取 st.table_stat(各家族同一口径)。
- reloptions:env_tablestats.reloptions(与 env 家族看到的同一串);autovac_enabled 看其中有没有 autovacuum_enabled=false。
- 膨胀:real_pages / real_bytes = 表本体大小;avg_row_width = pg_stats 各列 avg_width 之和 ——
  tables[].stats.avg_width 写了用它,没写按「表本体页数 × 每页可用字节 ÷ (1 + 正常膨胀 6–28%) ÷ reltuples − 行头 28」
  反推,统一环境里各表的估算膨胀落在正常范围。从没收集过统计的表(reltuples = 0)avg_row_width 为空。
- 冻结年龄:model/memvac_freeze(表级与库级同一套 relfrozenxid 与快照 xmin)。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from .. import noise
from ..model import env_tablestats, memvac_freeze as freeze
from ..model.catalog import PAGE, Table
from . import projector
from ._util import p_int

_SYS_SCHEMAS = frozenset({"pg_catalog", "information_schema", "snapshot", "dbe_perf", "dbe_pldeveloper", "cstore",
                          "pg_toast"})
_ROW_OVERHEAD = 28
_PAGE_USABLE = PAGE - 24
_BLOAT_MIN_BYTES = PAGE * 128
# 清理相关参数(pg_settings 里 autovacuum% 与 vacuum_cost% 的全部 17 个)与统一环境没写时的 openGauss 默认值
AUTOVAC_DEFAULTS: Dict[str, str] = {
    "autovacuum": "on", "autovacuum_analyze_scale_factor": "0.1", "autovacuum_analyze_threshold": "50",
    "autovacuum_freeze_max_age": "4000000000", "autovacuum_io_limits": "-1", "autovacuum_max_workers": "3",
    "autovacuum_mode": "mix", "autovacuum_naptime": "600", "autovacuum_vacuum_cost_delay": "20",
    "autovacuum_vacuum_cost_limit": "-1", "autovacuum_vacuum_scale_factor": "0.2",
    "autovacuum_vacuum_threshold": "50", "vacuum_cost_delay": "0", "vacuum_cost_limit": "200",
    "vacuum_cost_page_dirty": "20", "vacuum_cost_page_hit": "1", "vacuum_cost_page_miss": "10",
}


def _age_s(st, t: Optional[float]) -> Optional[float]:
    return None if t is None else max(0.0, st.t - t)


def _user_tables(st) -> List[Table]:
    return [t for t in st.model.catalog.tables_in(st.db) if t.schema.lower() not in _SYS_SCHEMAS]


def max_age(st) -> int:
    return int(float(st.param("autovacuum_freeze_max_age", AUTOVAC_DEFAULTS["autovacuum_freeze_max_age"])))


@projector("vacuum.autovac_settings")
def autovac_settings(st, params):
    return [{"name": n, "setting": st.param(n, d)} for n, d in sorted(AUTOVAC_DEFAULTS.items())]


def _dead_row(st, table: Table) -> Dict[str, Any]:
    s = st.table_stat(table.qualified)
    opts = env_tablestats.reloptions(table)
    c = s.counters
    return {"schema": table.schema, "table": table.name, "n_live_tup": s.n_live_tup, "n_dead_tup": s.n_dead_tup,
            "reltuples": float(s.reltuples), "table_bytes": int(table.total_bytes(st.t)),
            "last_autovacuum_age_s": _age_s(st, s.last_autovacuum), "last_vacuum_age_s": _age_s(st, s.last_vacuum),
            "vacuum_count": s.vacuum_count, "autovacuum_count": s.autovacuum_count,
            "n_tup_upd": int(c.get("n_tup_upd", 0)), "n_tup_hot_upd": int(c.get("n_tup_hot_upd", 0)),
            "n_tup_del": int(c.get("n_tup_del", 0)),
            "autovac_enabled": 0 if "autovacuum_enabled=false" in opts.lower().split(",") else 1, "reloptions": opts}


@projector("vacuum.dead_tuples")
def dead_tuples(st, params):
    rows = [_dead_row(st, t) for t in _user_tables(st)]
    rows.sort(key=lambda r: (-r["n_dead_tup"], r["schema"], r["table"]))
    return rows[:max(0, p_int(params, "limit", 50))]


def _avg_width(table: Table, reltuples: float, real_pages: int) -> Optional[int]:
    given = table.stats.get("avg_width")
    if given is not None:
        return int(given)
    if reltuples <= 0 or real_pages <= 0:
        return None
    bloat = 1.06 + 0.22 * noise.unit("bloat", table.qualified)
    return max(8, int(round(real_pages * _PAGE_USABLE / bloat / reltuples - _ROW_OVERHEAD)))


@projector("vacuum.bloat_estimate")
def bloat_estimate(st, params):
    rows = []
    for t in _user_tables(st):
        heap = int(t.heap_bytes(st.t))
        if heap <= _BLOAT_MIN_BYTES:
            continue
        s = st.table_stat(t.qualified)
        real_pages = heap // PAGE
        rows.append({"schema": t.schema, "table": t.name, "relpages": int(s.relpages), "real_pages": real_pages,
                     "reltuples": int(s.reltuples), "real_bytes": heap,
                     "avg_row_width": _avg_width(t, s.reltuples, real_pages)})
    rows.sort(key=lambda r: (-r["real_bytes"], r["schema"], r["table"]))
    return rows[:max(0, p_int(params, "limit", 50))]


@projector("vacuum.table_freeze_age")
def table_freeze_age(st, params):
    ceiling = max_age(st)
    aged = [(freeze.age(st, r), r) for r in freeze.relations(st, st.db)]
    aged = sorted(((a, r) for a, r in aged if a is not None), key=lambda x: (-x[0], x[1].qualified, x[1].partition))
    return [{"db": st.db, "schema_name": r.schema, "table_name": r.name, "partition_name": r.partition,
             "part_level": r.level, "is_partitioned": r.is_partitioned, "freeze_age": a, "max_age": ceiling,
             "table_bytes": r.bytes, "last_vacuum_age_s": _age_s(st, r.last_vacuum),
             "last_autovacuum_age_s": _age_s(st, r.last_autovacuum), "reloptions": r.reloptions}
            for a, r in aged[:max(0, p_int(params, "limit", 100))]]


@projector("vacuum.freeze_age")
def freeze_age(st, params):
    ceiling = max_age(st)
    table_age = st.param("vacuum_freeze_table_age", "4000000000")
    rows = [{"datname": db, "freeze_age": freeze.db_age(st, db), "max_age": ceiling, "freeze_table_age": table_age}
            for db in freeze.databases(st)]
    rows.sort(key=lambda r: (-r["freeze_age"], r["datname"]))
    return rows
