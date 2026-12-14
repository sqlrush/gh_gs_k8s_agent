"""数据盘占用:平台的磁盘使用率曲线、实例存储空间使用信息都从这里取。

  已用 = 库文件 + WAL 目录 + 其他占用
    库文件   = 各库大小之和(与 health.storage 同一口径:世界给的库大小与各表合计 × 1.004 + 24 MB 取大)+ pg_global;
    WAL 目录 = max(wal_keep_segments 个段文件 + 约两个检查点周期的日志量, 被扣住不能回收的日志 + 一个段)
               被扣住的日志 = max(复制槽保留量, 归档积压)—— 都是从此刻写入位置往回数,同一段日志不重复算;
    其他占用 = platform.metrics.disk.other_gb(不写按容量的 1.5%:运行日志、审计日志、core 文件等)。
  容量 = platform.metrics.disk.capacity_gb,不写取 host.disk_bytes。
复制槽保留量与归档积压来自库内模型:WAL_RETENTION / ARCHIVE_BACKLOG 里登记 (State, t) → 字节数 的函数,
默认各登记一个 —— 复制槽(model/health_repl.slot_retained_bytes,replication.slots,只在主库)与
归档积压(model/archive.backlog_bytes,archive.failing_from,只在主库);同一张表里多个函数取最大。
平时槽跟着备库走、归档跟得上,两项都远小于 wal_keep_segments,WAL 目录还是前一项。
备库是物理副本,库文件与主库一样大;WAL 目录各自按本节点的参数算。
"""
from __future__ import annotations

from typing import Callable, List

from . import archive, health_cfg, health_repl
from .platform_nodes import memo, spec

GIB = 1024.0 ** 3
MB = 1024.0 * 1024.0
SEGMENT_BYTES = 16 * MB
DEFAULT_DISK_BYTES = 4398046511104.0
DEFAULT_OTHER_SHARE = 0.015
TABLE_OVERHEAD = 1.004
CATALOG_BYTES = 24 * MB
CHECKPOINT_CYCLES = 2.0
DEFAULT_KEEP_SEGMENTS = 128
DEFAULT_CHECKPOINT_S = 900.0



def _slot_hold(st, t: float) -> float:
    if st.inst.is_standby:
        return 0.0
    return health_repl.slot_retained_bytes(st.im, st.model.doc, t)


# 复制槽保留的 WAL、尚未归档的 WAL:库内模型登记 (State, t) → 字节数;各表里取最大
WAL_RETENTION: List[Callable[[object, float], float]] = [_slot_hold]
ARCHIVE_BACKLOG: List[Callable[[object, float], float]] = [archive.backlog_bytes]


def capacity_bytes(st) -> float:
    given = spec(st).disk.capacity_gb
    if given is not None:
        return float(given) * GIB
    return float((st.model.doc.section("host") or {}).get("disk_bytes", DEFAULT_DISK_BYTES))


def other_bytes(st) -> float:
    given = spec(st).disk.other_gb
    return float(given) * GIB if given is not None else capacity_bytes(st) * DEFAULT_OTHER_SHARE


def db_bytes(st, db, t: float) -> float:
    """pg_database_size(与 projectors/health_schema.db_size 同一口径,换成任意时刻)。"""
    given = db.size.value(t)
    tables = sum(tb.total_bytes(t) for tb in st.model.catalog.tables_in(db.name))
    return max(given, tables * TABLE_OVERHEAD + CATALOG_BYTES if tables else given)


def db_files_bytes(st, t: float) -> float:
    """全部库(含 template0)加 pg_global 表空间。"""
    def calc() -> float:
        dbs = st.model.catalog.databases
        return sum(db_bytes(st, d, t) for d in dbs) + float(health_cfg.of(st).pg_global_bytes)
    return memo(st.model, ("plat-dbfiles", st.inst.name, t), calc)


def user_db_bytes(st, t: float) -> float:
    """业务库(默认库)的大小。"""
    db = next((d for d in st.model.catalog.databases if d.name == st.model.catalog.default_db), None)
    return db_bytes(st, db, t) if db is not None else 0.0


def _param_num(st, name: str, default: float, t: float) -> float:
    raw = st.model.identity.param(name, t, None, st.inst.name)
    try:
        return float(raw) if raw is not None else default
    except ValueError:
        return default


def slot_retained_bytes(st, t: float) -> float:
    return max([0.0] + [float(fn(st, t)) for fn in WAL_RETENTION])


def archive_backlog_bytes(st, t: float) -> float:
    return max([0.0] + [float(fn(st, t)) for fn in ARCHIVE_BACKLOG])


def wal_dir_bytes(st, t: float) -> float:
    keep = _param_num(st, "wal_keep_segments", DEFAULT_KEEP_SEGMENTS, t) * SEGMENT_BYTES
    cycle = _param_num(st, "checkpoint_timeout", DEFAULT_CHECKPOINT_S, t)
    rate = max(0.0, st.im.wal.rate.value(t))
    recent = CHECKPOINT_CYCLES * cycle * rate
    held = max(slot_retained_bytes(st, t), archive_backlog_bytes(st, t))
    return max(keep + recent, held + SEGMENT_BYTES)


def used_bytes(st, t: float) -> float:
    return db_files_bytes(st, t) + wal_dir_bytes(st, t) + other_bytes(st)


def usage_pct(st, t: float) -> float:
    cap = capacity_bytes(st)
    return min(100.0, used_bytes(st, t) / cap * 100.0) if cap > 0 else 0.0


def wal_segments(st, t: float) -> int:
    return int(wal_dir_bytes(st, t) // SEGMENT_BYTES)

