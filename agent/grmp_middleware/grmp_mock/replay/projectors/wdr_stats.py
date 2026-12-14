"""WDR 两个快照之间的对象级增量:wdr.cache、wdr.db_stat、wdr.db_summary、wdr.file_io、wdr.table_writes、wdr.waits。

每个快照存的是那一刻的累计计数(bigint,取整后只增不减),窗口值 = 结束快照 − 起始快照:
  - 表(snap_summary_statio_all_tables / snap_global_stat_all_tables):model/history_rel.table_stats
    (与 State.table_counters 同一来源;大字段写入与 health.table_writes 同一来源)。快照之后才建的表不在那个快照里。
  - 库(snap_summary_stat_database):model/history_inst.db_totals(全部库之和)。
  - 文件(snap_summary_file_iostat):model/history_rel.file_stats。
  - 等待(snap_global_wait_events):model/history_inst.wait_classes(State.wait_totals 按事件类型归类)。
连接方式照 SQL:外连接(起始端缺键按 0)的脚本只要结束快照在;内连接的(wdr.waits)两端都要在。
排序并列时按名字排,保证同一时刻重复调用结果一致(真库并列时顺序不定)。
"""
from __future__ import annotations

import math
from typing import Dict, Iterable, List, Optional, Tuple

from ..model import history_inst as hi
from ..model import history_rel as hr
from . import projector
from .wdr_common import limit_of, snap_pair, wdr_state

_SYSTEM_SCHEMAS = frozenset({"pg_catalog", "information_schema", "snapshot", "dbe_perf", "dbe_pldeveloper", "cstore",
                             "pg_toast"})
_SKIP_WAIT_CLASSES = frozenset({"STATUS", "NONE"})


def _ints(vals: Optional[Dict[str, float]], keys: Iterable[str]) -> Dict[str, int]:
    """快照里存的是 bigint:各计数先取整再相减。缺这一行的按 0。"""
    return {k: int(math.floor((vals or {}).get(k, 0.0) + 1e-6)) for k in keys}


def _tables_at(ws, snap) -> Dict[str, Tuple[object, Dict[str, float]]]:
    """快照时刻已存在的表 → (表, 累计计数)。"""
    if snap is None:
        return {}
    stats = hr.table_stats(ws, snap.t)
    out = {}
    for table in ws.model.catalog.tables:
        if table.created <= snap.t:
            out[table.qualified] = (table, stats.get(table.qualified, {}))
    return out


def _table_deltas(st, params, keys: Tuple[str, ...]) -> Optional[List[Tuple[object, Dict[str, int]]]]:
    """[(表, {键: 窗口增量})];结束快照不存在时返回 None。"""
    b, e = snap_pair(st, "b", "e", params)
    if e is None:
        return None
    ws = wdr_state(st)
    end, beg = _tables_at(ws, e), _tables_at(ws, b)
    out = []
    for q, (table, ev) in end.items():
        ei, bi = _ints(ev, keys), _ints(beg[q][1] if q in beg else None, keys)
        out.append((table, {k: ei[k] - bi[k] for k in keys}))
    return out


@projector("wdr.cache")
def cache(st, params):
    top = limit_of(params, "top", 20)
    keys = ("heap_blks_read", "idx_blks_read", "heap_blks_hit", "idx_blks_hit")
    deltas = _table_deltas(st, params, keys)
    if deltas is None:
        return []
    rows = []
    for table, d in deltas:
        phys = d["heap_blks_read"] + d["idx_blks_read"]
        if phys > 0:
            rows.append({"snap_relname": table.name, "phys_read": phys,
                         "logical_read": d["heap_blks_hit"] + d["idx_blks_hit"]})
    rows.sort(key=lambda r: (-r["phys_read"], r["snap_relname"]))
    return rows[:top]


def _db_delta(st, params, keys: Tuple[str, ...]) -> Dict[str, int]:
    """SUM(e − COALESCE(b, 0)),外层 COALESCE(…, 0):结束快照不在时一行 0。"""
    b, e = snap_pair(st, "b", "e", params)
    if e is None:
        return dict.fromkeys(keys, 0)
    ws = wdr_state(st)
    ev = _ints(hi.db_totals(ws, e.t), keys)
    bv = _ints(hi.db_totals(ws, b.t) if b is not None else None, keys)
    return {k: ev[k] - bv[k] for k in keys}


@projector("wdr.db_stat")
def db_stat(st, params):
    keys = ("xact_commit", "xact_rollback", "deadlocks", "temp_bytes", "blks_hit", "blks_read")
    return [_db_delta(st, params, keys)]


@projector("wdr.db_summary")
def db_summary(st, params):
    return [_db_delta(st, params, ("xact_commit", "blks_read", "blks_hit"))]


def _files_at(ws, snap, spcid: int) -> Dict[hr.FileKey, Tuple[int, int]]:
    if snap is None:
        return {}
    return {k: (int(math.floor(r + 1e-6)), int(math.floor(w + 1e-6))) for k, (r, w) in hr.file_stats(ws, snap.t, spcid).items()}


@projector("wdr.file_io")
def file_io(st, params):
    top = limit_of(params, "top", 20)
    b, e = snap_pair(st, "b", "e", params)
    if e is None:
        return []
    ws = wdr_state(st)
    spcid = hi.ext(ws).tablespace_oid
    end, beg = _files_at(ws, e, spcid), _files_at(ws, b, spcid)
    rows = []
    for key, (er, ew) in end.items():
        br, bw = beg.get(key, (0, 0))
        reads, writes = er - br, ew - bw
        if reads > 0 or writes > 0:
            rows.append({"filename": "db%d/spc%d/f%d" % (key.dbid, key.spcid, key.filenum),
                         "reads": reads, "writes": writes})
    rows.sort(key=lambda r: (-r["reads"], -r["writes"], r["filename"]))
    return rows[:top]


@projector("wdr.table_writes")
def table_writes(st, params):
    """表本体一行(is_toast 假)+ 大字段表折回所属表一行(is_toast 真);系统 schema 排除。"""
    top = limit_of(params, "top", 20)
    keys = ("n_tup_ins", "n_tup_upd", "n_tup_del") + hr.TOAST_KEYS
    deltas = _table_deltas(st, params, keys)
    if deltas is None:
        return []
    rows = []
    for table, d in deltas:
        if table.schema in _SYSTEM_SCHEMAS:
            continue
        for is_toast, (ki, ku, kd) in ((False, keys[:3]), (True, hr.TOAST_KEYS)):
            if d[ki] + d[ku] + d[kd] > 0:
                rows.append({"schema": table.schema, "table": table.name, "is_toast": is_toast,
                             "ins": d[ki], "upd": d[ku], "del": d[kd]})
    rows.sort(key=lambda r: (-(r["ins"] + r["upd"] + r["del"]), r["schema"], r["table"], r["is_toast"]))
    return rows[:top]


@projector("wdr.waits")
def waits(st, params):
    """内连接:两端快照都在才有行;STATUS 类不算;总等待时长为 0 的类不出。"""
    top = limit_of(params, "top", 20)
    b, e = snap_pair(st, "b", "e", params)
    if b is None or e is None:
        return []
    ws = wdr_state(st)
    end, beg = hi.wait_classes(ws, e.t), hi.wait_classes(ws, b.t)
    rows = []
    for cls, (ec, eu) in end.items():
        if cls.upper() in _SKIP_WAIT_CLASSES:
            continue
        bc, bu = beg.get(cls, (0, 0))
        if eu - bu > 0:
            rows.append({"wait_class": cls, "waits": ec - bc, "wait_us": eu - bu})
    rows.sort(key=lambda r: (-r["wait_us"], r["wait_class"]))
    return rows[:top]
