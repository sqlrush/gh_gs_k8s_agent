"""按关系(表、索引、大字段)的累计计数:WDR 快照里 snap_summary_statio_all_tables / snap_global_stat_all_tables /
snap_summary_file_iostat 在某一刻的值。全部自统计重置起算、只增不减。

- 表:与 State.table_counters 同一写法 —— aggregates.table_counters(负载曲线)+ aggregates.exec_table_counters
  (执行完的明确会话步骤 / 作业运行,history_stmt.exec_records),这里只是按模型缓存、一次算全部表。
- 大字段(TOAST):与 health.table_writes 同一来源 —— 世界 health.toast_rows_per_insert(每插入 / 更新一行写进
  TOAST 表的行数,model/health_cfg)× 本表的插入 + 更新行数;删除同比例;表的 TOAST 大小为 0 时没有大字段写入。
- 文件(snap_summary_file_iostat):每张表 / 分区 / 索引 / 大字段表一个文件,文件号取对象 OID(新建对象的
  relfilenode 与 OID 相同),表空间 pg_default(OID 1663,可在 history_ext.tablespace_oid 改)。
  读次数 = 物理读块数(一次读一块);分区表按各分区本体大小分摊,索引读按索引大小分摊。
  写次数 = 写入行数 × 每行刷脏块数,系数按统一环境里后台写(检查点 + bgwriter + 后端)的速率与写入行数之比推出,
  所以文件写合计与后台写同一量级;堆占六成、索引四成(按 HOT 更新折掉不动索引的那部分)。
"""
from __future__ import annotations

import functools
from typing import Dict, List, NamedTuple, Tuple

from .. import identity
from . import aggregates, health_cfg
from .history_stmt import exec_records

TOAST_KEYS = ("toast_ins", "toast_upd", "toast_del")
HEAP_WRITE_SHARE = 0.6


def _toast_part(table, vals: Dict[str, float], ratio: float, t: float) -> Dict[str, float]:
    """大字段表的插入 / 更新 / 删除行数(health_cfg.toast_ratio 的口径)。"""
    if ratio <= 0 or table.toast.value(t) <= 0:
        return dict.fromkeys(TOAST_KEYS, 0.0)
    return {"toast_ins": (vals["n_tup_ins"] + vals["n_tup_upd"]) * ratio, "toast_upd": 0.0,
            "toast_del": vals["n_tup_del"] * ratio}


@functools.lru_cache(maxsize=128)
def _all_tables(model, instance: str, origin: float, t: float,
                ratios: Tuple[Tuple[str, float], ...]) -> Tuple[Tuple[str, Tuple[Tuple[str, float], ...]], ...]:
    recs = exec_records(model, instance, origin, t)
    toast = dict(ratios)
    out = []
    for table in model.catalog.tables:
        q = table.qualified
        base = aggregates.table_counters(model.workload, instance, q, origin, t)
        extra = aggregates.exec_table_counters(model.workload, recs, q)
        vals = {k: base[k] + extra.get(k, 0.0) for k in base}
        vals.update(_toast_part(table, vals, toast.get(q.lower(), 0.0), t))
        out.append((q, tuple(sorted(vals.items()))))
    return tuple(out)


def table_stats(st, t: float) -> Dict[str, Dict[str, float]]:
    """t 时刻各表的累计计数(表计数器各键 + toast_ins / toast_upd / toast_del)。"""
    ratios = tuple(sorted(health_cfg.of(st).toast_ratio.items()))
    return {q: dict(v) for q, v in _all_tables(st.model, st.inst.name, float(st.stats_reset), float(t), ratios)}


# ---------------------------------------------------------------- 文件

class FileKey(NamedTuple):
    dbid: int
    spcid: int
    filenum: int


def _write_ratio(st) -> float:
    """每写一行刷几个块:统一环境后台写速率 ÷ 写入行速率(都取提问时刻的设定)。"""
    im = st.im
    blocks = sum(im.bg_counter(k, d).rate.value(0.0) for k, d in
                 (("buffers_checkpoint_per_s", 1830), ("buffers_clean_per_s", 310), ("buffers_backend_per_s", 42)))
    tuples = 0.0
    for sql in st.sqls:
        per = sum(v for tb in sql.tables for k, v in aggregates._table_rate_keys(sql, tb).items()  # noqa: SLF001
                  if k in ("n_tup_ins", "n_tup_upd", "n_tup_del"))
        tuples += sql.rate(0.0) * per
    return blocks / tuples if tuples > 0 else 0.5


def _heap_files(table, t: float) -> List[Tuple[int, float]]:
    """(文件号, 占本体的份额)。分区表每个分区一个文件。"""
    if not table.partitions:
        return [(table.oid, 1.0)]
    sizes = [(p.oid, max(p.heap.value(t), 1.0)) for p in table.partitions]
    total = sum(s for _o, s in sizes)
    return [(o, s / total) for o, s in sizes]


def _index_files(table, t: float) -> List[Tuple[int, float]]:
    live = table.live_indexes(t)
    sizes = [(i.oid, max(i.size.value(t), 1.0)) for i in live]
    total = sum(s for _o, s in sizes) or 1.0
    return [(o, s / total) for o, s in sizes]


def file_stats(st, t: float, spcid: int) -> Dict[FileKey, Tuple[float, float]]:
    """t 时刻各数据文件的 (物理读次数, 物理写次数) 累计。"""
    ratio = _write_ratio(st)
    out: Dict[FileKey, Tuple[float, float]] = {}
    stats = table_stats(st, t)
    for table in st.model.catalog.tables:
        db = st.model.catalog.database(table.db)
        dbid = db.oid if db else 0
        v = stats.get(table.qualified, {})
        writes = v.get("n_tup_ins", 0.0) + v.get("n_tup_upd", 0.0) + v.get("n_tup_del", 0.0)
        idx_writes = writes - v.get("n_tup_hot_upd", 0.0)
        for oid, share in _heap_files(table, t):
            out[FileKey(dbid, spcid, oid)] = (v.get("heap_blks_read", 0.0) * share,
                                             writes * ratio * HEAP_WRITE_SHARE * share)
        for oid, share in _index_files(table, t):
            out[FileKey(dbid, spcid, oid)] = (v.get("idx_blks_read", 0.0) * share,
                                             idx_writes * ratio * (1 - HEAP_WRITE_SHARE) * share)
        toast_rows = sum(v.get(k, 0.0) for k in TOAST_KEYS)
        if toast_rows > 0:
            out[FileKey(dbid, spcid, toast_oid(table))] = (0.0, toast_rows * ratio)
    return out


def toast_oid(table) -> int:
    return identity.oid_for("toast", table.qualified)
