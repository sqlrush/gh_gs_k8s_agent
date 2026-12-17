"""健康检查 · 对象与占用:health.invalid_index、partitions、stale_stats、unused_index、storage、db_info。

对象来自 st.model.catalog(业务库脚本按 dbName 连到该库,只看该库的表);表的大小处处用 catalog 的同一组曲线
(本体 + 索引 + TOAST),索引扫描来自 model/health_index(各索引之和 = 表的 idx_scan),统计信息新鲜度来自
核心的 st.table_stat(relpages、reltuples 是最近一次收集或清理那一刻的页数与行数)。
备库上统计收集器是本机的:没有 ANALYZE 记录,n_live_tup 为 0;pg_class 与 pg_stats 随复制与主库一致。
分区表:tables[] 写了 partitions 明细的按明细数(策略取 tables[].partition_strategy,默认 r);
没写明细的按 health.partitioned 的提示(见 model/health_cfg.py)。
"""
from __future__ import annotations

import re
from typing import List, Optional, Sequence, Tuple

from ..identity import oid_for
from ..model import health_cfg as hc
from ..model import health_index as hi
from ..model import tablestats, wl_world
from ..model.catalog import PAGE
from . import _util as u
from . import projector

_DEFAULT_SYS = ("pg_catalog", "information_schema", "snapshot", "dbe_perf", "dbe_pldeveloper", "cstore", "pg_toast")
_ANALYZE_KEYS = ("last_analyze", "last_autoanalyze")
_DEFAULT_STAT_COLS = 6
_ENCODING_ID = {"UTF8": 7, "SQL_ASCII": 0}          # UTF8 = 7 取自现场 GaussDB 的 pg_database 报文;其余待核实


def _schemas_excluded(params, key: str = "schema_filter") -> Tuple[str, ...]:
    raw = u.p_str(params, key)
    names = tuple(re.findall(r"'([^']*)'", str(params.get(key, "") or ""))) if raw else ()
    return names or _DEFAULT_SYS


def _tables(st, excluded: Sequence[str] = _DEFAULT_SYS):
    return [t for t in st.model.catalog.tables_in(st.db) if t.schema not in excluded]


@projector("health.invalid_index")
def invalid_index(st, params):
    n = sum(1 for t in _tables(st) for i in t.live_indexes(st.t) if not i.valid)
    return [{"cnt": n}]


@projector("health.partitions")
def partitions(st, params):
    hints = hc.of(st).partitioned
    rows = []
    for t in _tables(st):
        if t.partitions:
            rows.append((t.schema, t.name, len(t.partitions), str(t.extra.get("partition_strategy", "r"))))
        elif t.qualified.lower() in hints:
            h = hints[t.qualified.lower()]
            rows.append((t.schema, t.name, h.parts, h.strategy))
    rows.sort(key=lambda r: (-r[2], r[0], r[1]))
    return [{"schema": s, "table": n, "parts": p, "strategy": k} for s, n, p, k in rows if p > 0]


# -- 统计信息新鲜度 ------------------------------------------------------------------

# 收集时刻(含自动收集按天往前推)用核心 tablestats.event_at;TableStat 的 last_* 在备库、统计重置前为空,
# 不能拿来判断 pg_stats 有没有统计。


def _analyzed(st, table) -> bool:
    """此刻之前做过 ANALYZE(手工或自动)没有:pg_stats 里有没有这张表的列统计。不受统计重置、主备之分影响。"""
    events = st.model.table_stats[table.qualified].events
    return any(tablestats.event_at(k, events[k], st.t, table.created) is not None for k in _ANALYZE_KEYS)


def _stale_row(st, table) -> dict:
    """reltuples / relpages / n_live_tup / last_* 取核心 st.table_stat(各家族同一口径);备库上统计收集器是本机的。"""
    ts = st.table_stat(table.qualified)

    def when(x: Optional[float]):
        return "never" if x is None else st.local(x).replace(microsecond=0)

    return {"tbl_name": table.qualified, "frozen_pages": float(ts.relpages),
            "cur_pages": float(int(table.heap_bytes(st.t) // PAGE)), "frozen_tuples": int(ts.reltuples),
            "live_tuples": int(ts.n_live_tup),
            "stat_columns": (len(table.columns) or _DEFAULT_STAT_COLS) if _analyzed(st, table) else 0,
            "last_analyze": when(ts.last_analyze), "last_autoanalyze": when(ts.last_autoanalyze)}


def _stale_order(r: dict):
    fp, cp = r["frozen_pages"], r["cur_pages"]
    drift = abs(cp - fp) / fp if fp > 0 else 0.0
    return (not (r["stat_columns"] == 0 or fp == 0), -drift, -cp, r["tbl_name"])


@projector("health.stale_stats")
def stale_stats(st, params):
    min_rows = u.p_int(params, "min_rows", 10000)
    min_pages = u.p_int(params, "min_pages", 128)
    limit = u.p_int(params, "limit", 50)
    rows = [_stale_row(st, t) for t in _tables(st, _schemas_excluded(params))]
    rows = [r for r in rows if r["frozen_tuples"] > min_rows or r["cur_pages"] > min_pages]
    return sorted(rows, key=_stale_order)[:max(0, limit)]


# -- 索引用量 -----------------------------------------------------------------------

def _index_rows(st, table) -> List[dict]:
    tc = st.table_stat(table.qualified).counters
    usage = hi.index_usage(st, table)
    out = []
    for name, use in usage.items():
        idx = use.index
        out.append({"idx_name": "%s.%s" % (table.schema, name), "table_name": table.name,
                    "idx_scan": hc.counter(use.idx_scan), "idx_tup_read": hc.counter(use.idx_tup_read),
                    "idx_tup_fetch": hc.counter(use.idx_tup_fetch), "idx_bytes": int(idx.size.value(st.t)),
                    "indisprimary": 1 if idx.primary else 0, "indisunique": 1 if (idx.unique or idx.primary) else 0,
                    "table_seq_scan": hc.counter(tc["seq_scan"]), "table_idx_scan": hc.counter(tc["idx_scan"])})
    return out


@projector("health.unused_index")
def unused_index(st, params):
    min_bytes = u.p_int(params, "min_bytes", 0)
    limit = u.p_int(params, "limit", 50)
    rows = [r for t in _tables(st, _schemas_excluded(params)) for r in _index_rows(st, t) if r["idx_bytes"] > min_bytes]
    rows.sort(key=lambda r: (r["idx_scan"], -r["idx_bytes"], r["idx_name"]))
    return rows[:max(0, limit)]


# -- 占用量与库信息 ------------------------------------------------------------------

def db_size(st, db) -> int:
    """pg_database_size:世界给的库大小;库里各表(本体 + 索引 + TOAST)加起来更大时取后者再加约 0.4% 的系统表与空闲空间映射。"""
    given = db.size.value(st.t)
    tables = sum(t.total_bytes(st.t) for t in st.model.catalog.tables_in(db.name))
    return int(max(given, tables * 1.004 + 24 * 1024 * 1024 if tables else given))


@projector("health.storage")
def storage(st, params):
    """GRMP 账号按管理员权限设定,对每个库、表空间都有权限(bytes 不为空)。template0 不允许连接,不列。"""
    dbs = st.model.catalog.databases
    rows = [{"kind": "database", "name": d.name, "bytes": db_size(st, d)} for d in dbs if d.name != "template0"]
    rows.append({"kind": "tablespace", "name": "pg_default", "bytes": sum(db_size(st, d) for d in dbs)})
    rows.append({"kind": "tablespace", "name": "pg_global", "bytes": int(hc.of(st).pg_global_bytes)})
    return sorted(rows, key=lambda r: (-r["bytes"], r["kind"], r["name"]))


def _owner_oid(st, owner: str) -> int:
    return 10 if owner == st.model.identity.initial_user else oid_for("role", owner)


@projector("health.db_info")
def db_info(st, params):
    """select pg_encoding_to_char(encoding) as encoding_name, * from pg_database(去掉三个系统库)。
    列与取值的写法照现场 GaussDB 的报文(datfrozenxid 为 0、64 位冻结号在 datfrozenxid64)。"""
    frozen = int(st.im.xid.value(st.t - 2.6 * 86400))
    limits = wl_world.spec_of(st.model.doc).db_connlimit       # databases[].connlimit(v1.7.1,与 pg_database 视图同源)
    out = []
    for d in st.model.catalog.databases:
        if d.name in ("template1", "postgres", "template0"):
            continue
        out.append({"encoding_name": d.encoding, "datname": d.name, "datdba": _owner_oid(st, d.owner),
                    "encoding": _ENCODING_ID.get(d.encoding.upper(), 7), "datcollate": "C", "datctype": "C",
                    "datistemplate": False, "datallowconn": True, "datconnlimit": limits.get(d.name, -1), "datlastsysoid": 12888,
                    "datfrozenxid": 0, "dattablespace": 1663, "datcompatibility": d.compat, "datacl": None,
                    "datfrozenxid64": frozen, "datminmxid": 2, "dattimezone": "PRC", "dattype": "D"})
    return out
