"""实例级与库级的累计值在某一刻的样子(WDR 快照里 snap_summary_stat_database、snap_global_wait_events、
snap_global_bgwriter_stat、snap_global_file_redo_iostat 的口径),以及本家族的可选世界小节。

世界小节 history_ext(统一环境默认值在场景目录 _base/history.yaml):
  history_ext:
    redo_blocks_per_write: 3.5        # redo 每次物理写平均写几个 8KB 块(基线录像 728 块 / 207 次)
    tablespace_oid: 1663              # 数据文件所在表空间(pg_default)
口径:
  - 库级(snap_summary_stat_database 各库之和,自统计重置):直接取 State.db_stat 逐库相加(pg_stat_database 同源)。
  - 检查点次数:State.bgwriter(定时按 bgwriter.checkpoint_timeout_s 推,请求触发按 bgwriter.checkpoints_req_per_h)。
  - 等待按类(LOCK_EVENT / LWLOCK_EVENT / IO_EVENT / STATUS):State.wait_totals 逐事件向下取整,按 realtime_stats.wait_class
    归类后相加(与 waitevent 家族逐事件的行、真库按类 SUM 同一口径)。
  - redo 写:主库日志字节(InstanceModel.wal)÷ 8KB = 块数,块数 ÷ redo_blocks_per_write = 写次数。
    备库按「写入类计数器为 0」处理(备库接收日志的写是否计入 file_redo_iostat,待核实)。
"""
from __future__ import annotations

import functools
import math
from dataclasses import dataclass
from typing import Dict, Tuple

from .realtime_stats import wait_class

WAIT_CLASSES = ("LOCK_EVENT", "LWLOCK_EVENT", "IO_EVENT", "STATUS")
REDO_BLOCK = 8192.0


@dataclass(frozen=True)
class Ext:
    redo_blocks_per_write: float
    tablespace_oid: int


@functools.lru_cache(maxsize=64)
def _ext(model) -> Ext:
    spec = model.doc.section("history_ext") or {}
    if not isinstance(spec, dict):
        raise ValueError("history_ext 一节要写成映射")
    per_write = float(spec.get("redo_blocks_per_write", 3.5))
    if per_write <= 0:
        raise ValueError("history_ext.redo_blocks_per_write 要大于 0")
    return Ext(redo_blocks_per_write=per_write, tablespace_oid=int(spec.get("tablespace_oid", 1663)))


def ext(st) -> Ext:
    return _ext(st.model)


_DB_KEYS = ("xact_commit", "xact_rollback", "deadlocks", "temp_bytes", "blks_hit", "blks_read")


def db_totals(st, t: float) -> Dict[str, int]:
    """全部库之和(各库先取整再相加,快照表里每个库一行 bigint)。"""
    out = dict.fromkeys(_DB_KEYS, 0)
    for db in st.model.catalog.databases:
        row = st.db_stat(db.name, t)
        for k in _DB_KEYS:
            out[k] += int(math.floor(float(row[k]) + 1e-6))
    return out


def wait_classes(st, t: float) -> Dict[str, Tuple[int, int]]:
    """等待类 → (次数, 总时长微秒),自实例启动累计。快照表里每个事件一行 bigint,
    所以逐个事件先向下取整再按类相加(与 waitevent 家族、真库按类 SUM 一致)。"""
    acc: Dict[str, list] = {c: [0, 0] for c in WAIT_CLASSES}
    for event, w in st.wait_totals(t).items():
        cur = acc.setdefault(wait_class(event), [0, 0])
        cur[0] += int(math.floor(w.count))
        cur[1] += int(math.floor(w.time_us))
    return {k: (v[0], v[1]) for k, v in acc.items()}


def checkpoints(st, t: float) -> Tuple[int, int]:
    """(定时触发, 请求触发) 的检查点次数,自统计重置(与 pg_stat_bgwriter 同源)。"""
    bg = st.bgwriter(t)
    return int(bg["checkpoints_timed"]), int(bg["checkpoints_req"])


def redo(st, t: float) -> Tuple[int, int]:
    """(redo 物理写次数, 写入块数),自实例启动累计。"""
    if st.is_standby:
        return 0, 0
    blocks = max(0.0, st.im.wal.value(t)) / REDO_BLOCK
    return int(math.floor(blocks / ext(st).redo_blocks_per_write)), int(math.floor(blocks))
