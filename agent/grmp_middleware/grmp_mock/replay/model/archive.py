"""日志归档:从某时刻起归档失败(archive 一节)时,归档位置、失败次数、最后失败的日志、最后成功时刻随时间推进。

世界文件(可选,不写 = 归档一直正常):
  archive:
    failing_from: T-27h            # 从此归档命令一直失败(必填)
    until: null                    # 恢复时刻(不写 = 至今仍失败);恢复后按 CATCHUP_BPS 追平积压
    reason: 归档目标空间不足         # 失败原因(平台巡检「归档状态」的结果文字里用)
    retry_s: 60                    # 归档线程每轮连试 3 次失败后等这么久再来(默认 60 秒,同 PostgreSQL 归档线程)
    force_recycle_at: null         # 可选:日志因归档跟不上被强制回收的时刻(gs_pitr_get_warning_for_xlog_force_recycle 转真,
                                   #       这之后缺的日志补不回来,恢复时间段留下永久缺口,要等下一次成功的全量备份)

口径(归档只在主库上做;段文件 16 MB):
  - 正常:当前段之前的段都已归档,归档位置 = 当前写入位置所在段的起点,落后不到一个段;
  - 失败期间:归档位置停在 failing_from 那一刻所在段的起点,失败的那个段(下一个要归档的)就是「最后失败的日志」;
    落后量 = 此刻写入位置 − 归档位置,随 WAL 生成速率积分增长,这部分日志不能回收,计入 WAL 目录(model/platform_disk);
  - 失败次数:每轮(间隔 retry_s)连试 3 次、每次隔 1 秒,只增不减;最后失败时刻是不晚于此刻的最后一次尝试;
  - 最后成功:失败开始前最后归档的那个段(归档位置之前的一段)与它归档完成的时刻(写满那一刻);
  - 可恢复时间段止于「已归档的日志写到哪一刻」(failing_from 前后,差不到一个段的写入时间);
    每晚自动全量备份在归档失败期间开始的,备份结束时等不到日志归档而失败(model/platform_backup)。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, List, Mapping, Optional, Tuple

from ..world import WorldDoc, WorldError
from . import health_repl as hr

SEGMENT_BYTES = 16 * 1024 * 1024
SEGS_PER_XLOGID = (1 << 32) // SEGMENT_BYTES
TIMELINE = 1
ATTEMPTS_PER_ROUND = 3            # pgarch.c NUM_ARCHIVE_RETRIES
ATTEMPT_GAP_S = 1.0               # 同一轮里两次尝试之间睡 1 秒
DEFAULT_RETRY_S = 60.0            # 一轮失败后等下一轮(PGARCH_AUTOWAKE_INTERVAL)
CATCHUP_BPS = 256.0 * 1024 * 1024 # 恢复后追平积压的速度(待核实)
_KEYS = frozenset({"failing_from", "until", "reason", "retry_s", "force_recycle_at"})


@dataclass(frozen=True)
class ArchiveSpec:
    failing_from: float
    until: Optional[float]
    reason: str
    retry_s: float
    force_recycle_at: Optional[float]

    def failing(self, t: float) -> bool:
        return self.failing_from <= t and (self.until is None or t < self.until)


@dataclass(frozen=True)
class ArchiveStatus:
    """t 时刻的归档状况(位置是字节数,8 字节对齐;时刻是场景秒)。"""
    failing: bool
    archived_pos: int                 # 已归档到的位置(下一个要归档的段的起点)
    current_pos: int                  # 此刻写入位置
    failed_count: int                 # 失败次数(自失败开始累计,只增不减)
    last_failed_wal: Optional[str]
    last_failed_time: Optional[float]
    last_archived_wal: str
    last_archived_time: float
    force_recycle_warn: bool

    @property
    def lag_bytes(self) -> int:
        return self.current_pos - self.archived_pos


# -- 解析 --------------------------------------------------------------------------

def _time(doc: WorldDoc, raw: Any, where: str) -> Optional[float]:
    try:
        return doc.at_or_none(raw)
    except ValueError as exc:
        raise WorldError("%s 写法不对:%s" % (where, exc)) from exc


def _retry(raw: Any) -> float:
    try:
        val = float(DEFAULT_RETRY_S if raw is None else raw)
    except (TypeError, ValueError) as exc:
        raise WorldError("archive.retry_s 要是秒数,收到 %r" % (raw,)) from exc
    if not 1.0 <= val <= 3600.0:
        raise WorldError("archive.retry_s 要在 1–3600 秒之间,收到 %r" % (raw,))
    return val


def parse(doc: WorldDoc) -> Optional[ArchiveSpec]:
    raw = doc.section("archive")
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise WorldError("archive 一节要写成映射,收到 %r" % (raw,))
    unknown = sorted(set(map(str, raw)) - _KEYS)
    if unknown:
        raise WorldError("archive 有认不出的键 %s(可写:%s)" % (", ".join(unknown), ", ".join(sorted(_KEYS))))
    start = _time(doc, raw.get("failing_from"), "archive.failing_from")
    if start is None:
        raise WorldError("archive 一节要写 failing_from(从哪一刻起归档失败)")
    until = _time(doc, raw.get("until"), "archive.until")
    recycle = _time(doc, raw.get("force_recycle_at"), "archive.force_recycle_at")
    if until is not None and until <= start:
        raise WorldError("archive.until 要晚于 failing_from")
    if recycle is not None and (recycle < start or (until is not None and recycle >= until)):
        raise WorldError("archive.force_recycle_at 要落在归档失败期间(failing_from 到 until 之间)")
    return ArchiveSpec(start, until, str(raw.get("reason") or ""), _retry(raw.get("retry_s")), recycle)


def spec_of(doc: WorldDoc) -> Optional[ArchiveSpec]:
    """本世界的归档剧本(按世界缓存)。"""
    return doc.memo("archive-spec", lambda: parse(doc))


# -- 位置与计数 ----------------------------------------------------------------------

def seg_floor(pos: float) -> int:
    return int(pos) // SEGMENT_BYTES * SEGMENT_BYTES


def wal_name(pos: int) -> str:
    """位置所在段文件的文件名(时间线 + 段号,24 位十六进制)。"""
    seg = int(pos) // SEGMENT_BYTES
    return "%08X%08X%08X" % (TIMELINE, seg // SEGS_PER_XLOGID, seg % SEGS_PER_XLOGID)


def _primary_im(model):
    return model.instances[model.doc.primary().name]


def archived_pos(im, spec: Optional[ArchiveSpec], t: float) -> int:
    cur = seg_floor(im.primary_lsn(t))
    if spec is None or t < spec.failing_from:
        return cur
    frozen = seg_floor(im.primary_lsn(spec.failing_from))
    if spec.failing(t):
        return frozen
    return min(cur, seg_floor(frozen + CATCHUP_BPS * (t - spec.until)))


def _attempts(spec: ArchiveSpec, t: float) -> Tuple[int, Optional[float]]:
    """(到 t 为止的失败次数, 最后一次失败的时刻)。恢复之后不再增加。"""
    end = t if spec.until is None else min(t, spec.until - 1e-6)
    if end < spec.failing_from:
        return 0, None
    rounds = int(math.floor((end - spec.failing_from) / spec.retry_s))
    last0 = spec.failing_from + rounds * spec.retry_s
    in_round = min(ATTEMPTS_PER_ROUND, int(math.floor((end - last0) / ATTEMPT_GAP_S)) + 1)
    return rounds * ATTEMPTS_PER_ROUND + in_round, last0 + (in_round - 1) * ATTEMPT_GAP_S


def status(model, t: float) -> ArchiveStatus:
    """t 时刻的归档状况(取主库的 WAL 位置;世界没写 archive 一节时是一直正常的样子)。"""
    im = _primary_im(model)
    spec = spec_of(model.doc)
    cur = hr.align(im.primary_lsn(t))
    pos = archived_pos(im, spec, t)
    done = hr.time_at_lsn(im, pos, model.doc.instance_start, t)
    count, last_fail = _attempts(spec, t) if spec is not None else (0, None)
    failing = spec is not None and spec.failing(t)
    return ArchiveStatus(failing=failing, archived_pos=pos, current_pos=cur, failed_count=count,
                         last_failed_wal=wal_name(pos) if count else None, last_failed_time=last_fail,
                         last_archived_wal=wal_name(max(0, pos - SEGMENT_BYTES)), last_archived_time=done,
                         force_recycle_warn=bool(spec and spec.force_recycle_at is not None
                                                 and t >= spec.force_recycle_at))


# -- 给平台侧用的几样 ------------------------------------------------------------------

def backlog_bytes(st, t: float) -> float:
    """还没归档、因此不能回收的日志(只在主库;正常时不到一个段,不计)。"""
    spec = spec_of(st.model.doc)
    if spec is None or st.inst.is_standby or t < spec.failing_from:
        return 0.0
    im = _primary_im(st.model)
    return max(0.0, hr.align(im.primary_lsn(t)) - archived_pos(im, spec, t))


def restorable_until(st, t: float) -> Optional[float]:
    """已归档的日志写到了哪一刻(可恢复时间段的终点不能晚于它);归档正常、已追平时返回 None(不限)。"""
    spec = spec_of(st.model.doc)
    if spec is None or t < spec.failing_from:
        return None
    im = _primary_im(st.model)
    pos = archived_pos(im, spec, t)
    if pos >= seg_floor(im.primary_lsn(t)):
        return None
    return hr.time_at_lsn(im, pos, st.model.doc.instance_start, t)


def permanent_gaps(st) -> List[Tuple[float, Optional[float]]]:
    """日志被强制回收留下的永久缺口:[(缺口开始, 归档恢复时刻或 None)]。没被强制回收的失败,恢复后追平就没有缺口。"""
    spec = spec_of(st.model.doc)
    if spec is None or spec.force_recycle_at is None:
        return []
    im = _primary_im(st.model)
    start = hr.time_at_lsn(im, archived_pos(im, spec, spec.failing_from), st.model.doc.instance_start,
                           spec.failing_from)
    return [(start, spec.until)]


def backup_blocked(st, end: float) -> bool:
    """在 end 结束的全量备份等不等得到它要的日志归档:结束时归档仍在失败、或积压还没追平,备份就失败。"""
    spec = spec_of(st.model.doc)
    if spec is None or end < spec.failing_from:
        return False
    return spec.failing(end) or restorable_until(st, end) is not None
