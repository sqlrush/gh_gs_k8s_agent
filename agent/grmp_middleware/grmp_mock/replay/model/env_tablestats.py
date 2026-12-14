"""表的目录信息里 env / change / vacuum 家族要的几样:此刻存在的表、表级参数(pg_class.reloptions)、建表人。

表统计(活死元组、last_*、reltuples / relpages、扫描次数)一律取核心的 State.table_stat(model/tablestats.py),
这里不再另算,保证同一张表在各家族脚本里数字一致。

世界文件写法(tables[] 的扩展键,都可选):
  tables:
    - name: acct.t_acct_txn
      reloptions: {autovacuum_enabled: "false"}   # 用户设的表级参数;也可写列表 ["fillfactor=80"]
      creator: ops_admin                          # pg_object.creator;不写取 owner
      dropped: D0 01:40:12                        # 删表时刻:此后在 pg_class / pg_object 里查不到
      modified: [D-3 22:10:05]                    # ALTER TABLE 时刻(pg_object.mtime 只在这类操作刷新,见 env_objects)
口径(openGauss 源码行为,GaussDB 商用版待核实):
  - 行存表建表时内核自动带上 orientation=row(在前)与 compression=no(在后),用户写的居中。
"""
from __future__ import annotations

from typing import Any, List, Mapping, Optional

from .catalog import Table

# openGauss 行存表建表时自动带上的表级参数:orientation 在前,用户写的居中,compression 在后(待核实)
_RELOPT_HEAD = ("orientation", "row")
_RELOPT_TAIL = ("compression", "no")


def _opt_text(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    return str(val)


def _user_options(table: Table) -> List[tuple]:
    user = table.extra.get("reloptions") or {}
    if isinstance(user, Mapping):
        return [(str(k), _opt_text(v)) for k, v in user.items()]
    pairs = []
    for item in user:
        key, _, val = str(item).partition("=")
        pairs.append((key.strip(), val.strip()))
    return pairs


def reloptions(table: Table) -> str:
    """pg_class.reloptions 的文本写法(array_to_string(…, ','))。"""
    pairs = _user_options(table)
    names = {k for k, _ in pairs}
    out = ([] if "orientation" in names else [_RELOPT_HEAD]) + pairs
    if "compression" not in names:
        out.append(_RELOPT_TAIL)
    return ",".join("%s=%s" % (k, v) for k, v in out)


def creator(table: Table) -> str:
    return str(table.extra.get("creator", table.owner))


def dropped_at(st, table: Table) -> Optional[float]:
    raw = table.extra.get("dropped")
    return None if raw is None else st.model.doc.at(raw)


def tables_of(st, db: Optional[str] = None) -> List[Table]:
    """本库(默认 st.db)此刻已经存在的用户表。"""
    name = st.db if db is None else db
    out = []
    for table in st.model.catalog.tables_in(name):
        gone = dropped_at(st, table)
        if table.created <= st.t and (gone is None or st.t < gone):
            out.append(table)
    return out
