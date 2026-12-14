"""规划器眼里的表与索引:冻结的 relpages / reltuples、实时块数、按密度折算的行数、列宽、收集统计的时刻。

口径(PostgreSQL 9.2 / openGauss 的 plancat.c、estimate_rel_size,GaussDB 商用版待核实):
  - 表:冻结值取 st.table_stat(最近一次收集或清理那一刻);实时块数 = 此刻本体字节 ÷ 8 KB;
    规划器用的行数 = rint(reltuples / relpages × 实时块数);从未收集过(relpages = 0)时按列宽推密度。
  - 索引:规划器用实时块数(RelationGetNumberOfBlocks)与表的规划行数;pg_class 里的 relpages / reltuples
    冻结在最近一次收集 / 清理或建索引那一刻(sqltune.indexes 输出的是后者)。
  - 收集时刻:世界 tables[].stats 里 last_analyze / last_autoanalyze 的原始时刻(不受统计重置影响:pg_stats 与
    pg_class 随收集写入系统表,重置统计只清 pg_stat_* 计数器)。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Optional, Tuple

from .catalog import PAGE, Index, Table
from .tablestats import event_at

TUPLE_HEADER = 24 + 4          # 元组头(对齐后)+ 行指针
PAGE_HEADER = 24
_FIXED_WIDTH = {"bigint": 8, "int8": 8, "integer": 4, "int": 4, "int4": 4, "smallint": 2, "int2": 2, "date": 8,
                "timestamp": 8, "timestamptz": 8, "boolean": 1, "bool": 1, "oid": 4, "double precision": 8,
                "float8": 8, "real": 4, "float4": 4}


def base_type(typ: str) -> str:
    return typ.split("(")[0].strip().lower()


def avg_width(name: str, typ: str) -> int:
    """列的平均宽度(pg_stats.avg_width 口径):定长按类型;变长按声明长度与列名估典型取值。"""
    base = base_type(typ)
    if base in _FIXED_WIDTH:
        return _FIXED_WIDTH[base]
    if base == "numeric":
        return 7 if "amount" in name or "bal" in name or "cost" in name else 6
    m = re.search(r"\((\d+)", typ)
    decl = int(m.group(1)) if m else 0
    if base in ("char", "character", "bpchar"):
        return decl + 1 if decl else 2
    if base == "text":
        return 860 if "req" in name else (1310 if "resp" in name else 120)
    if "acct" in name:
        return 20
    if decl:
        return max(2, min(decl, int(decl * 0.55) + 1))
    return 16


@dataclass(frozen=True)
class PTable:
    table: Table
    relpages: int            # pg_class 冻结值
    reltuples: float
    curpages: int            # 实时块数
    rows: float              # 规划器用的行数

    @property
    def name(self) -> str:
        return self.table.name

    @property
    def qualified(self) -> str:
        return self.table.qualified

    def width_of(self, column: str) -> int:
        typ = dict(self.table.columns).get(column)
        return avg_width(column, typ) if typ else 8

    def row_width(self) -> int:
        return sum(avg_width(c, t) for c, t in self.table.columns) or 32


def raw_events(st, table: Table, kinds: Tuple[str, ...], t: float) -> Optional[float]:
    """kinds 这几类事件中 ≤ t 的最近一次(原始时刻,不受统计重置影响)。取法同核心 tablestats.event_at:
    世界只写了最近一次的自动清理 / 收集,更早的按每天同一钟点往前推(建表前没有)。"""
    spec = st.model.table_stats.get(table.qualified)
    if spec is None:
        return None
    hits = [event_at(k, tuple(spec.events.get(k, ())), t, table.created) for k in kinds]
    hits = [x for x in hits if x is not None]
    return max(hits) if hits else None


def analyzed_at(st, table: Table, t: float) -> Optional[float]:
    return raw_events(st, table, ("last_analyze", "last_autoanalyze"), t)


def refreshed_at(st, table: Table, t: float) -> Optional[float]:
    return raw_events(st, table, ("last_analyze", "last_autoanalyze", "last_vacuum", "last_autovacuum"), t)


def planner_table(st, table: Table, t: float) -> PTable:
    ts = st.table_stat(table.qualified, t)
    curpages = max(1, int(math.ceil(table.heap_bytes(t) / PAGE)))
    relpages, reltuples = int(ts.relpages), float(ts.reltuples)
    if relpages > 0:
        rows = float(round(reltuples / relpages * curpages))
    else:
        width = sum(avg_width(c, ty) for c, ty in table.columns) + TUPLE_HEADER
        rows = float(round((PAGE - PAGE_HEADER) / float(max(width, 1)) * max(curpages, 10)))
    return PTable(table=table, relpages=relpages, reltuples=reltuples, curpages=curpages, rows=max(rows, 1.0))


@dataclass(frozen=True)
class PIndex:
    index: Index
    pages: int               # 规划器用:实时块数
    tuples: float            # 规划器用:表的规划行数
    relpages: int            # pg_class 冻结值
    reltuples: float

    @property
    def name(self) -> str:
        return self.index.name


def planner_index(st, ptable: PTable, index: Index, t: float) -> PIndex:
    pages = max(1, int(math.ceil(index.size.value(t) / PAGE)))
    refresh = refreshed_at(st, ptable.table, t)
    if index.created is not None and (refresh is None or index.created > refresh):
        refresh = index.created
    if refresh is None:
        relpages, reltuples = 1, 0.0
    else:
        relpages = max(1, int(math.ceil(index.size.value(refresh) / PAGE)))
        reltuples = float(round(ptable.table.row_count(refresh)))
    return PIndex(index=index, pages=pages, tuples=ptable.rows, relpages=relpages, reltuples=reltuples)


def tree_height(pages: float, tuples: float) -> int:
    """btree 树高(_bt_getrootheight 的近似):按每页平均条目数当扇出反推。"""
    if pages <= 1 or tuples <= 1:
        return 0
    fanout = max(2.0, tuples / pages)
    return max(0, int(math.ceil(math.log(tuples) / math.log(fanout))) - 1)


def find_table(st, name: str, db: Optional[str] = None) -> Optional[Table]:
    """按 schema.表 或裸表名找表;db 给了就只在该库里找。"""
    q = name.lower().strip('"')
    pool = st.model.catalog.tables_in(db) if db else st.model.catalog.tables
    for tb in pool:
        if tb.qualified.lower() == q:
            return tb
    bare = q.split(".")[-1]
    for tb in pool:
        if tb.name.lower() == bare and "." not in q:
            return tb
    return None
