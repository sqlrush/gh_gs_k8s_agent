"""pg_object(对象的创建 / 修改时刻与创建者):表与索引从 catalog 推,过程、包、视图等写在 objects 一节。

内核行为约定(00-总览,对照 openGauss 源码;GaussDB 商用版待核实):
  - 表:ctime = 建表时刻;mtime 只在 ALTER TABLE 类操作时刷新(改列、改名、改表级参数),写在表的 modified 上;
  - CREATE INDEX 只给索引自己新建一行(ctime = 索引的 created),不刷新表的 mtime;
  - DROP INDEX / DROP TABLE 只删掉对象自己那一行,也不刷新表的 mtime —— 被删的对象在 pg_object 里查不到痕迹;
  - 建表时一起建的主键索引与表同一时刻。
  - pg_object 每个库各有一份:只列本库的对象。

世界文件写法:
  tables:                                   # catalog 的表与索引上加几个可选键
    - name: acct.t_cust_info
      created: D-638 09:41:05
      creator: ops_admin                    # 不写取 owner
      modified: [D-1 22:16:05]              # ALTER TABLE 类操作的时刻(单个或列表)
      dropped: D0 01:00:00                  # 整表删掉的时刻(之后 pg_object、统计视图都查不到)
      indexes:
        - {name: idx_cust_info_mobile, cols: [mobile], created: D-1 22:17:48, creator: ops_admin}
  objects:                                  # 表与索引以外的对象(实体列表,按 name 合并)
    - {name: trade.p_calc_fee, type: procedure, creator: dev_deploy, created: D-203 14:02:33,
       modified: [D-1 22:20:31], db: coredb}
type 取 procedure / function(P)、package(包头 S 与包体 B 两行;包体单独改过写 body_modified)、view(v)、sequence(s)。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import noise
from .catalog import Index, Table
from .env_tablestats import creator as table_creator
from .env_tablestats import tables_of

_TYPE_CODE = {"procedure": "P", "function": "P", "view": "v", "sequence": "s", "table": "r"}


@dataclass(frozen=True)
class ObjectRow:
    object_type: str
    schema: str
    name: str
    creator: str
    ctime: float
    mtime: float
    is_primary: Optional[int]       # 只有索引有:1 主键 / 0 非主键;其余对象为空

    @property
    def latest(self) -> float:
        return max(self.ctime, self.mtime)


def _times(doc, raw: Any) -> Tuple[float, ...]:
    if raw is None or raw == "":
        return ()
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    return tuple(sorted(doc.at(x) for x in items))


def _last_le(times: Sequence[float], t: float, floor: float) -> float:
    hits = [x for x in times if floor <= x <= t]
    return hits[-1] if hits else floor


def _raw_index_specs(st) -> Dict[str, Mapping[str, Any]]:
    out: Dict[str, Mapping[str, Any]] = {}
    for spec in st.model.doc.raw.get("tables") or []:
        for ix in spec.get("indexes") or []:
            out[str(ix.get("name", "")).lower()] = ix
    return out


def _table_row(st, table: Table) -> ObjectRow:
    doc = st.model.doc
    mtime = _last_le(_times(doc, table.extra.get("modified")), st.t, table.created)
    return ObjectRow("r", table.schema, table.name, table_creator(table), table.created, mtime, None)


def _index_ctime(table: Table, ix: Index) -> float:
    if ix.created is not None:
        return ix.created
    if ix.primary:
        return table.created
    # 剧本没写建索引时刻:建表后几分钟到几天内陆续建好(确定性)
    return table.created + 60 + noise.unit("ixctime", table.qualified, ix.name) * 86400 * 3


def _index_rows(st, table: Table, specs: Mapping[str, Mapping[str, Any]]) -> List[ObjectRow]:
    out = []
    for ix in table.live_indexes(st.t):
        spec = specs.get(ix.name.lower()) or {}
        ctime = _index_ctime(table, ix)
        mtime = _last_le(_times(st.model.doc, spec.get("modified")), st.t, ctime)
        who = str(spec.get("creator", table_creator(table)))
        out.append(ObjectRow("i", ix.schema, ix.name, who, ctime, mtime, 1 if ix.primary else 0))
    return out


def _object_rows(st, spec: Mapping[str, Any]) -> List[ObjectRow]:
    doc = st.model.doc
    db = str(spec.get("db", doc.raw.get("business_db", "postgres")))
    created = doc.at(spec.get("created", doc.instance_start - 86400 * 300))
    dropped = doc.at_or_none(spec.get("dropped"))
    if db != st.db or created > st.t or (dropped is not None and dropped <= st.t):
        return []
    full = str(spec["name"])
    schema, _, name = full.rpartition(".")
    who = str(spec.get("creator", spec.get("owner", "app_owner")))
    kind = str(spec.get("type", "procedure")).lower()
    mtime = _last_le(_times(doc, spec.get("modified")), st.t, created)
    if kind == "package":
        body_m = _last_le(_times(doc, spec.get("body_modified", spec.get("modified"))), st.t, created)
        return [ObjectRow("S", schema or "public", name, who, created, mtime, None),
                ObjectRow("B", schema or "public", name, who, created, body_m, None)]
    return [ObjectRow(_TYPE_CODE.get(kind, "P"), schema or "public", name, who, created, mtime, None)]


def objects_at(st) -> List[ObjectRow]:
    """本库此刻 pg_object 里的业务对象(系统 schema 的对象不在世界里,也就不出现)。"""
    specs = _raw_index_specs(st)
    out: List[ObjectRow] = []
    for table in tables_of(st):
        out.append(_table_row(st, table))
        out.extend(_index_rows(st, table, specs))
    for spec in st.model.doc.raw.get("objects") or []:
        out.extend(_object_rows(st, spec))
    return out


def recent(st, hours: float) -> List[ObjectRow]:
    """近 hours 小时内新建或修改过的对象,按最近一次时刻倒序(change.recent_ddl 的口径)。"""
    since = st.t - hours * 3600.0
    hits = [o for o in objects_at(st) if o.ctime >= since or o.mtime >= since]
    return sorted(hits, key=lambda o: (-o.latest, o.schema, o.name))
