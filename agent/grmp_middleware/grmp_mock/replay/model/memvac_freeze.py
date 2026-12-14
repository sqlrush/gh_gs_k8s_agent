"""冻结年龄:表级(pg_class / pg_partition 的 relfrozenxid64)与库级(pg_database.datfrozenxid64)同一口径。

  年龄(t) = 快照 xmin(t) − relfrozenxid;relfrozenxid 由「T 时刻的年龄」反推(T 时刻的快照 xmin − 年龄;
  快照 xmin 被两阶段事务压住时以压住的值为准,剧本写的「T 时刻年龄」就是 T 时刻查到的数),
  之后随事务号消耗自然增长;剧本点名的防回卷 worker 结束后,冻结下限推到「结束时刻的 xmin − vacuum_freeze_min_age」
  (PostgreSQL 9.2 的算法,待核实)。
  T 时刻的年龄:memvac.xid.table_age / tables[].stats.freeze_age 写了用它;没写的用户表按表名在 table_age_range 里取;
  系统表按库、表名在 catalog_age_range 里取(memvac.xid.catalog_age 给了某库的值,该库最老的系统表就是这个年龄)。
  库级年龄 = 本库各表(含系统表)的最大年龄;template0 不允许连接,不出现。
  分区:catalog 写了分区明细的,每个分区一行(part_level 1,年龄可写 table_age["schema.表/分区名"],
  不写按表的年龄 × 0.6–1.0);分区表本体一行(is_partitioned 1),年龄 = 最老的分区(VACUUM 后按分区最小值回写)。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional, Tuple

from .. import noise
from . import env_tablestats
from .catalog import Table
from .memvac_autovac import _sweep_run
from .memvac_cfg import of as cfg_of
from .memvac_xid import snapshot_xmin, snapshot_xmin_at, xmin_at

ROW_OPTS = "orientation=row,compression=no"
# 每个库里都有的系统表:(schema, 表名, 大小字节)。共享系统表在各库的 pg_class 里都看得到。
SYS_TABLES: Tuple[Tuple[str, str, int], ...] = (
    ("pg_catalog", "pg_statistic", 9437184), ("pg_catalog", "pg_attribute", 6291456), ("pg_catalog", "pg_proc", 4194304),
    ("pg_catalog", "pg_class", 2097152), ("pg_catalog", "pg_depend", 2490368), ("pg_catalog", "pg_description", 655360),
    ("pg_catalog", "pg_type", 458752), ("pg_catalog", "pg_index", 196608), ("pg_catalog", "pg_operator", 270336),
    ("pg_catalog", "pg_rewrite", 1572864), ("pg_catalog", "pg_constraint", 106496), ("pg_catalog", "pg_amop", 98304),
    ("pg_catalog", "pg_amproc", 73728), ("pg_catalog", "pg_opclass", 40960), ("pg_catalog", "pg_cast", 32768),
    ("pg_catalog", "pg_namespace", 8192), ("pg_catalog", "pg_attrdef", 16384), ("pg_catalog", "pg_trigger", 8192),
    ("pg_catalog", "pg_inherits", 0), ("pg_catalog", "pg_language", 8192), ("pg_catalog", "pg_aggregate", 32768),
    ("pg_catalog", "pg_partition", 16384), ("pg_catalog", "pg_object", 98304), ("pg_catalog", "gs_package", 0),
    ("pg_catalog", "pg_job", 8192), ("pg_catalog", "pg_collation", 270336), ("pg_catalog", "pg_extension", 8192),
    ("pg_catalog", "pg_largeobject", 0), ("pg_catalog", "pg_database", 8192), ("pg_catalog", "pg_authid", 16384),
    ("pg_catalog", "pg_auth_members", 8192), ("pg_catalog", "pg_tablespace", 8192), ("pg_catalog", "pg_shdepend", 8192),
    ("pg_catalog", "pg_db_role_setting", 8192), ("pg_catalog", "gs_asp", 0), ("pg_catalog", "statement_history", 0),
    ("db4ai", "snapshot", 0),
)
# 只在 postgres 库里有数据的系统表与 WDR 快照表(大小字节)
POSTGRES_SIZES = {"pg_catalog.gs_asp": 1_825_000_000, "pg_catalog.statement_history": 2_960_000_000}
WDR_TABLES: Tuple[Tuple[str, int], ...] = (
    ("snapshot", 49152), ("tables_snap_timestamp", 9_830_400), ("snap_summary_statement", 3_221_225_472),
    ("snap_global_wait_events", 412_090_368), ("snap_summary_stat_user_tables", 268_435_456),
    ("snap_global_os_runtime", 15_073_280),
)


@dataclass(frozen=True)
class Rel:
    db: str
    schema: str
    name: str
    partition: str
    level: int
    is_partitioned: int
    age_t: float                  # T 时刻的年龄(分区表本身为 0,表示 relfrozenxid 为 0)
    bytes: int
    last_vacuum: Optional[float]
    last_autovacuum: Optional[float]
    reloptions: str
    table: Optional[Table] = None

    @property
    def qualified(self) -> str:
        return "%s.%s" % (self.schema, self.name)


# -- T 时刻的年龄 ------------------------------------------------------------------------

def _user_age(st, key: str) -> float:
    cfg = cfg_of(st)
    if key.lower() in cfg.table_age:
        return cfg.table_age[key.lower()]
    lo, hi = cfg.table_age_range
    return lo + (hi - lo) * noise.unit("freeze-age", key.lower())


def _sys_ages(st, db: str, names: List[str]) -> List[float]:
    cfg = cfg_of(st)
    lo, hi = cfg.catalog_age_range
    raw = [lo + (hi - lo) * noise.unit("sys-age", db, n) for n in names]
    if db not in cfg.catalog_age or not raw:
        return raw
    top = max(raw)
    return [cfg.catalog_age[db] * (r / top if r < top else 1.0) for r in raw]


# -- 关系列表 ------------------------------------------------------------------------------

def _sweep_last(st, qualified: str, db: str) -> Optional[float]:
    """系统表上周期清理最近一次结束的时刻(早于统计重置的不显示)。"""
    origin = st.model.doc.instance_start
    for s in cfg_of(st).sweep:
        if s.table.lower() != qualified.lower() or s.db != db:
            continue
        k = int(math.floor((st.t - origin - s.phase) / s.period))
        ends = [r.end for r in (_sweep_run(s, origin, i) for i in (k - 1, k) if i >= 0) if r.end is not None and r.end <= st.t]
        if ends and max(ends) >= st.stats_reset:
            return max(ends)
    return None


def _sys_rels(st, db: str) -> List[Rel]:
    items = [(s, n, size) for s, n, size in SYS_TABLES]
    if db == "postgres":
        items += [("snapshot", n, size) for n, size in WDR_TABLES]
    ages = _sys_ages(st, db, ["%s.%s" % (s, n) for s, n, _ in items])
    out = []
    for (schema, name, size), age in zip(items, ages):
        q = "%s.%s" % (schema, name)
        size = POSTGRES_SIZES.get(q, size) if db == "postgres" else size
        opts = "" if schema == "pg_catalog" else ROW_OPTS
        out.append(Rel(db, schema, name, "", 0, 0, age, int(size), None, _sweep_last(st, q, db), opts))
    return out


def _user_rels(st, table: Table) -> List[Rel]:
    stat = st.table_stat(table.qualified)
    opts = env_tablestats.reloptions(table)
    last = (stat.last_vacuum, stat.last_autovacuum)
    if not table.partitions:
        return [Rel(table.db, table.schema, table.name, "", 0, 0, _user_age(st, table.qualified),
                    int(table.heap_bytes(st.t)), *last, opts, table)]
    parent_age = _user_age(st, table.qualified)
    parts = []
    for p in table.partitions:
        key = "%s/%s" % (table.qualified, p.name)
        cfg_age = cfg_of(st).table_age.get(key.lower())
        age = cfg_age if cfg_age is not None else parent_age * (0.6 + 0.4 * noise.unit("part-age", key))
        parts.append(Rel(table.db, table.schema, table.name, p.name, 1, 0, age, int(p.heap.value(st.t)), *last, opts,
                         table))
    # 分区表本体的 relfrozenxid64 是 VACUUM 后按各分区最小值回写的(年龄 = 最老的分区),大小是各分区之和
    head = Rel(table.db, table.schema, table.name, "", 0, 1, max(r.age_t for r in parts), int(table.heap_bytes(st.t)),
               *last, opts, table)
    return [head] + parts


def relations(st, db: str) -> List[Rel]:
    """某库的全部关系(系统表 + 用户表 + 分区)。一次调用内缓存。"""
    cache = st.__dict__.setdefault("_memvac_cache", {})
    key = ("rels", db)
    if key not in cache:
        rels = _sys_rels(st, db)
        for t in st.model.catalog.tables_in(db):
            rels.extend(_user_rels(st, t))
        cache[key] = rels
    return cache[key]


# -- 年龄 ---------------------------------------------------------------------------------

def _wraparound_reset(st, rel: Rel) -> Optional[int]:
    """剧本点名的防回卷 worker 已结束 → 新的冻结下限。"""
    freeze_min = float(st.param("vacuum_freeze_min_age", "2000000000") or 2e9)
    ends = [w.end for w in cfg_of(st).workers
            if w.wraparound and w.end is not None and w.end <= st.t and w.table.lower() == rel.qualified.lower()
            and not rel.partition]
    return None if not ends else int(xmin_at(st, max(ends)) - freeze_min)


def relfrozenxid(st, rel: Rel) -> int:
    if rel.age_t <= 0:
        return 0
    reset = _wraparound_reset(st, rel)
    if reset is not None:
        return max(3, reset)
    return max(3, int(snapshot_xmin_at(st, 0.0) - rel.age_t))


def age(st, rel: Rel) -> Optional[int]:
    """年龄;relfrozenxid 不到 3(分区表本身)返回 None。"""
    frozen = relfrozenxid(st, rel)
    if frozen < 3:
        return None
    return max(0, snapshot_xmin(st) - frozen)


def databases(st) -> List[str]:
    """允许连接的库(template0 不允许)。"""
    return [d.name for d in st.model.catalog.databases if d.name != "template0"]


def db_age(st, db: str) -> int:
    ages = [a for a in (age(st, r) for r in relations(st, db)) if a is not None]
    return max(ages) if ages else 0
