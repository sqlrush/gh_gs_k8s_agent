"""静态元数据:库、账号、表、索引、分区、列。只在变更事件处变化。

世界文件写法(tables 一节,大小可写 *_gb 或 *_bytes,行数可写曲线):
  - name: trade.t_order
    rows: 120000000
    heap_gb: 120
    toast_gb: 0
    columns: [[order_id, bigint], [cust_no, varchar(32)], [order_time, timestamp]]
    indexes:
      - {name: pk_t_order, cols: [order_id], primary: true, size_gb: 2.6}
      - {name: idx_order_cust_time, cols: [cust_no, order_time], created: D-200 02:10:00}
    partitions: [{name: p202412, rows: ..., heap_gb: 8.4, index_gb: 3.3, bound: "2025-01-01"}]
    # 或按月自动生成(相对 T 所在月份;合计按各分区覆盖的天数分摊,当月只算到 T 当天):
    # monthly: {from: -24, to: 0, prefix: p, rows: 2180000000, heap_gb: 203.6, index_gb: 81.2}
    #   → p202412 … p202612,bound 是下个月 1 号
    # 分区表上的索引默认是本地索引(local: true):大小 = 各分区 index 之和,不重复计进表的索引大小
    stats: {last_autoanalyze: T-3h, n_dead_tup: [[T-2h, 1000], [T, 5000]]}
OID 没写的按出现顺序确定性分配:库从 16384、表与索引从 24576 起。
"""
from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import series
from ..series import Curve
from ..world import WorldDoc, WorldError
from . import proc_colstats

GB = 1024.0 ** 3
PAGE = 8192
_TYPE_WIDTH = {"bigint": 8, "int8": 8, "integer": 4, "int": 4, "int4": 4, "smallint": 2, "date": 4,
               "timestamp": 8, "timestamptz": 8, "numeric": 10, "boolean": 1, "oid": 4}


@dataclass(frozen=True)
class Database:
    name: str
    oid: int
    compat: str = "A"
    owner: str = "rdsAdmin"
    size: Curve = field(default_factory=lambda: Curve.constant(0))
    encoding: str = "UTF8"


@dataclass(frozen=True)
class Index:
    name: str
    schema: str
    table: str
    oid: int
    cols: Tuple[str, ...]
    size: Curve
    unique: bool = False
    primary: bool = False
    created: Optional[float] = None
    dropped: Optional[float] = None
    valid: bool = True
    local: bool = False             # 分区表的本地索引:大小记在各分区上,这里是各分区之和

    def exists(self, t: float) -> bool:
        return (self.created is None or self.created <= t) and (self.dropped is None or t < self.dropped)

    def definition(self) -> str:
        kind = "UNIQUE INDEX" if self.unique or self.primary else "INDEX"
        return "CREATE %s %s ON %s.%s USING btree (%s) TABLESPACE pg_default" % (
            kind, self.name, self.schema, self.table, ", ".join(self.cols))


@dataclass(frozen=True)
class Partition:
    name: str
    oid: int
    rows: Curve
    heap: Curve
    index: Curve
    bound: str = ""


@dataclass(frozen=True)
class Table:
    schema: str
    name: str
    oid: int
    db: str
    rows: Curve
    heap: Curve
    toast: Curve
    columns: Tuple[Tuple[str, str], ...]
    indexes: Tuple[Index, ...]
    partitions: Tuple[Partition, ...]
    owner: str
    stats: Mapping[str, Any]
    created: float
    extra: Mapping[str, Any] = field(default_factory=dict)

    @property
    def qualified(self) -> str:
        return "%s.%s" % (self.schema, self.name)

    def live_indexes(self, t: float) -> Tuple[Index, ...]:
        return tuple(i for i in self.indexes if i.exists(t))

    def index_bytes(self, t: float) -> float:
        own = sum(i.size.value(t) for i in self.live_indexes(t) if not i.local)
        return own + sum(p.index.value(t) for p in self.partitions)

    def heap_bytes(self, t: float) -> float:
        if self.partitions:
            return sum(p.heap.value(t) for p in self.partitions)
        return self.heap.value(t)

    def total_bytes(self, t: float) -> float:
        return self.heap_bytes(t) + self.index_bytes(t) + self.toast.value(t)

    def row_count(self, t: float) -> float:
        if self.partitions:
            return sum(p.rows.value(t) for p in self.partitions)
        return self.rows.value(t)


def _size(spec: Mapping[str, Any], stem: str, doc: WorldDoc, default: float = 0.0) -> Curve:
    if stem + "_gb" in spec:
        return series.parse(spec[stem + "_gb"], doc.question_clock).scaled(GB)
    if stem + "_mb" in spec:
        return series.parse(spec[stem + "_mb"], doc.question_clock).scaled(1024.0 ** 2)
    if stem + "_bytes" in spec:
        return series.parse(spec[stem + "_bytes"], doc.question_clock)
    return Curve.constant(default)


def _col_width(typ: str) -> int:
    base = typ.split("(")[0].strip().lower()
    if base in _TYPE_WIDTH:
        return _TYPE_WIDTH[base]
    m = re.search(r"\((\d+)", typ)
    return max(4, int(m.group(1)) // 2) if m else 16


def _estimate_index_bytes(rows: float, cols: Sequence[str], columns: Mapping[str, str]) -> float:
    """剧本没写索引大小时按行数与列宽推算:每条索引项 = 列宽 + 8 字节项头 + 4 字节行指针,填充率约 0.75。"""
    width = sum(_col_width(columns.get(c, "bigint")) for c in cols) + 12
    return rows * width / 0.75 // PAGE * PAGE


class _OidSeq:
    def __init__(self, start: int):
        self._next = start

    def take(self, given: Any = None) -> int:
        if given is not None:
            return int(given)
        val = self._next
        self._next += 1
        return val


def _indexes(spec: Mapping[str, Any], schema: str, table: str, rows: Curve, columns: Mapping[str, str],
             doc: WorldDoc, oids: _OidSeq, parts: Sequence[Partition] = ()) -> Tuple[Index, ...]:
    out = []
    for ix in spec.get("indexes") or []:
        cols = tuple(ix.get("cols") or ())
        if not cols:
            raise WorldError("表 %s.%s 的索引 %s 没写 cols" % (schema, table, ix.get("name")))
        local = bool(ix.get("local", bool(parts)))
        size = _size(ix, "size", doc, default=-1.0)
        if local and parts:
            size = Curve.constant(sum(p.index.value(0) for p in parts))
        elif size.value(0) < 0:
            size = Curve.constant(_estimate_index_bytes(rows.value(0), cols, columns))
        out.append(Index(name=str(ix["name"]), schema=schema, table=table, oid=oids.take(ix.get("oid")), cols=cols,
                         size=size, unique=bool(ix.get("unique")), primary=bool(ix.get("primary")),
                         created=doc.at_or_none(ix.get("created")), dropped=doc.at_or_none(ix.get("dropped")),
                         valid=bool(ix.get("valid", True)), local=local and bool(parts)))
    return tuple(out)


def _month_start(d: _dt.date, months: int) -> _dt.date:
    idx = d.year * 12 + (d.month - 1) + months
    return _dt.date(idx // 12, idx % 12 + 1, 1)


def _monthly(spec: Mapping[str, Any], doc: WorldDoc) -> List[Dict[str, Any]]:
    """按月分区:名字 prefix+YYYYMM,大小 / 行数按覆盖天数分摊(当月到 T 当天为止)。"""
    m = spec["monthly"]
    ref = doc.ref_date
    spans = []
    for k in range(int(m.get("from", -11)), int(m.get("to", 0)) + 1):
        lo, hi = _month_start(ref, k), _month_start(ref, k + 1)
        days = max(0, (min(hi, ref + _dt.timedelta(days=1)) - lo).days)
        spans.append(("%s%s" % (m.get("prefix", "p"), lo.strftime("%Y%m")), hi, days))
    total = float(sum(d for _, _, d in spans)) or 1.0
    out = []
    for name, hi, days in spans:
        part = {"name": name, "bound": hi.isoformat(), "rows": float(m.get("rows", 0)) * days / total}
        for stem in ("heap_gb", "index_gb"):
            part[stem] = float(m.get(stem, 0)) * days / total
        out.append(part)
    return out


def _partitions(spec: Mapping[str, Any], doc: WorldDoc, oids: _OidSeq) -> Tuple[Partition, ...]:
    out = []
    items = list(spec.get("partitions") or []) + (_monthly(spec, doc) if spec.get("monthly") else [])
    for p in items:
        out.append(Partition(name=str(p["name"]), oid=oids.take(p.get("oid")),
                             rows=series.parse(p.get("rows", 0), doc.question_clock),
                             heap=_size(p, "heap", doc), index=_size(p, "index", doc), bound=str(p.get("bound", ""))))
    return tuple(out)


def _table(spec: Mapping[str, Any], doc: WorldDoc, oids: _OidSeq, default_db: str) -> Table:
    full = str(spec["name"])
    if "." not in full:
        raise WorldError("表名要写成 schema.表:%r" % full)
    schema, name = full.split(".", 1)
    columns = tuple((str(c[0]), str(c[1])) for c in spec.get("columns") or [])
    proc_colstats.validate_overrides(full, columns, spec.get("column_stats"))   # 写错在载入时报,不等有人查列统计
    rows = series.parse(spec.get("rows", 0), doc.question_clock)
    oid = oids.take(spec.get("oid"))
    parts = _partitions(spec, doc, oids)
    return Table(schema=schema, name=name, oid=oid, db=str(spec.get("db", default_db)), rows=rows,
                 heap=_size(spec, "heap", doc), toast=_size(spec, "toast", doc), columns=columns,
                 indexes=_indexes(spec, schema, name, rows, dict(columns), doc, oids, parts),
                 partitions=parts, owner=str(spec.get("owner", "app_owner")),
                 stats=dict(spec.get("stats") or {}), created=doc.at(spec.get("created", doc.instance_start - 86400 * 400)),
                 extra={k: v for k, v in spec.items() if k not in _TABLE_KEYS})


_TABLE_KEYS = frozenset({"name", "oid", "db", "rows", "heap_gb", "heap_mb", "heap_bytes", "toast_gb", "toast_mb",
                         "toast_bytes", "columns", "indexes", "partitions", "monthly", "owner", "stats", "created"})


@dataclass(frozen=True)
class Catalog:
    databases: Tuple[Database, ...]
    tables: Tuple[Table, ...]
    default_db: str

    def database(self, name: str) -> Optional[Database]:
        return next((d for d in self.databases if d.name == name), None)

    def table(self, qualified: str) -> Optional[Table]:
        q = qualified.lower()
        for t in self.tables:
            if t.qualified.lower() == q or t.name.lower() == q:
                return t
        return None

    def require_table(self, qualified: str) -> Table:
        t = self.table(qualified)
        if t is None:
            raise WorldError("世界里没有表 %s" % qualified)
        return t

    def tables_in(self, db: str) -> Tuple[Table, ...]:
        return tuple(t for t in self.tables if t.db == db)

    def index(self, name: str) -> Optional[Index]:
        for t in self.tables:
            for i in t.indexes:
                if i.name.lower() == name.lower():
                    return i
        return None


def build(doc: WorldDoc) -> Catalog:
    dbs_spec = doc.section("databases") or [{"name": "postgres"}]
    db_oids = _OidSeq(16384)
    dbs = []
    for d in dbs_spec:
        oid = 15 if d["name"] == "postgres" and "oid" not in d else db_oids.take(d.get("oid"))
        dbs.append(Database(name=str(d["name"]), oid=oid, compat=str(d.get("compat", "A")),
                            owner=str(d.get("owner", "rdsAdmin")), size=_size(d, "size", doc),
                            encoding=str(d.get("encoding", "UTF8"))))
    default_db = str(doc.raw.get("business_db", next((d.name for d in dbs if d.name != "postgres"), "postgres")))
    oids = _OidSeq(24576)
    tables = tuple(_table(t, doc, oids, default_db) for t in doc.section("tables") or [])
    names = [t.qualified for t in tables]
    dup = {n for n in names if names.count(n) > 1}
    if dup:
        raise WorldError("表重名:%s" % ", ".join(sorted(dup)))
    return Catalog(databases=tuple(dbs), tables=tables, default_db=default_db)
