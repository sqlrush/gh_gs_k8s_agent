"""平台备份:每晚自动全量备份(按策略派生)、剧本写的备份记录、备份带来的主机负荷、可恢复时间段。

备份记录 = 剧本 platform.backups.runs + 按策略派生的每晚自动全量备份(nightly: false 关掉):
  - 策略窗口按**剧本帧**(题面钟点那一套,与 D0 09:30 这类时刻同帧;东八区)理解:start_time "01:30-02:30" 即剧本帧
    每天 01:30 起,哪天也按剧本帧的日子算;给调用方看的窗口字符串换到显示帧(platform_time.shown_window,精确到分),
    派生备份的起跑时刻(剧本帧窗口起点 + 抖动)换到显示帧后仍落在它里面;period 是 ISO 周几
    (1 = 周一 … 7 = 周日)。策略可写 changed_at + previous_start_time:改动之前的夜里按旧窗口;
  - 开始时刻 = 窗口起点 + 0–90 秒的确定性抖动;耗时 = 库文件大小 ÷ 备份吞吐(约 1.05 GB/s)± 6%;
    备份文件大小 = 库文件 × 压缩比 0.38;
  - 某天(显示日期)剧本写了 runs 的,那天不再派生;保留 keep_days 天,更早的不列(最近一次成功的全量备份始终保留)。
  - 备份进程的主机负荷(主节点):派生的自动备份按 platform.backups.load(默认 CPU 6%、读 380 MB/s、写 0);
    剧本写的 runs 默认不加,写 load: true 按 backups.load、写 {cpu_pct, read_mbps, write_mbps} 另给;
    进行中(没写 end)的从开始一直算到此刻。负荷经 host_extra 进平台主机曲线与 env.os_runtime。
  - 归档失败(世界 archive 一节,model/archive.py):结束时归档仍在失败、或积压还没追平的派生备份失败,
    原因「归档日志不连续」(全量备份要等它结束位置之前的日志归档完)。剧本写的 runs 照写的为准。
可恢复时间段 = 从保留期内最早一次成功全量备份的结束时刻起,到「此刻减一个段文件的归档延迟」为止的连续区间;
  归档失败期间终点不晚于「已归档的日志写到的那一刻」(archive.restorable_until),追平后恢复原样;
  永久缺口(ARCHIVE_GAPS 登记 (State) → [(起, 止)],默认登记 archive.permanent_gaps:日志被强制回收的那段)把它切开:
  缺口开始之后、缺口之后第一次成功全量备份结束之前的时间都不可恢复。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, List, Optional, Sequence, Tuple

from .. import noise
from . import archive, platform_disk, platform_time
from .platform_ids import hex32
from .platform_nodes import ids, memo, primary_name, spec
from .platform_spec import BackupLoad, BackupRun

FULL, DIFF = "full", "diff"
SUCCESS, FAILED, RUNNING = "success", "failed", "running"
BACKUP_SUFFIX = "br14"
BACKUP_GBPS = 1.05
DURATION_JITTER = 0.06
START_JITTER_S = 90.0
COMPRESS_RATIO = 0.38
ARCHIVE_DELAY_S = 60.0
FUTURE_DAYS = 2
GIB = 1024.0 ** 3
DAY = 86400.0

ARCHIVE_BROKEN = "归档日志不连续"

# 永久的归档缺口:库内模型登记 (State) → [(缺口开始, 缺口结束或 None)];默认是日志被强制回收的那段
ARCHIVE_GAPS: List[Callable[[object], Sequence[Tuple[float, Optional[float]]]]] = [archive.permanent_gaps]


@dataclass(frozen=True)
class Backup:
    key: str
    type: str                 # full / diff
    start: float
    end: Optional[float]      # 结束时刻(running 且剧本没写结束时为 None)
    status: str               # 最终状态 success / failed / running
    reason: str
    size_bytes: float
    auto: bool                # 自动(策略触发)或手动
    derived: bool             # 按策略派生的每晚备份
    load: Optional[BackupLoad] = None     # 跑的时候主节点主机上的负荷;None = 不加

    def loaded(self, t: float) -> bool:
        """t 时刻这次备份在给主机加负荷(有负荷、已开始、还没结束;没写结束的一直算)。"""
        return self.load is not None and self.start <= t and (self.end is None or t < self.end)

    def visible(self, t: float) -> bool:
        return self.start <= t

    def status_at(self, t: float) -> str:
        return RUNNING if self.end is None or self.end > t else self.status

    def end_at(self, t: float) -> Optional[float]:
        return self.end if self.end is not None and self.end <= t else None


def _window_begin(st, day0: float) -> float:
    """那天自动备份窗口的起点:策略改过的,按旧窗口算出的起点早于改动时刻就用旧窗口。"""
    pol = spec(st).policy
    if pol.changed_at is not None:
        old = platform_time.clock_at(st, day0, pol.previous_start_time.split("-")[0])
        if old < pol.changed_at:
            return old
    return platform_time.clock_at(st, day0, pol.start_time.split("-")[0])


def _date_of(st, t: float) -> str:
    """剧本帧的日子(某天写了 runs 就不派生、抖动种子都按它)。"""
    return platform_time.story_local(st, t).strftime("%Y-%m-%d")


def _duration(st, start: float) -> float:
    size = platform_disk.db_files_bytes(platform_state(st), start)
    return size / GIB / BACKUP_GBPS * noise.jitter(1.0, DURATION_JITTER, "plat-bk-dur", round(start))


def platform_state(st):
    """主节点的 State(备份按主节点的库文件算)。"""
    from .platform_nodes import node_state
    return node_state(st, primary_name(st))


def _nightly(st) -> List[Backup]:
    sp = spec(st)
    if not sp.nightly:
        return []
    taken = {_date_of(st, r.start) for r in sp.runs if r.type == FULL}
    out = []
    for back in range(sp.policy.keep_days + 2, -FUTURE_DAYS, -1):
        day0 = platform_time.day_start(st, 0.0, back)
        if platform_time.story_local(st, day0).isoweekday() not in sp.policy.weekdays():
            continue
        begin = _window_begin(st, day0)
        start = begin + noise.unit("plat-bk-start", ids(st).seed, _date_of(st, begin)) * START_JITTER_S
        if _date_of(st, start) in taken:
            continue
        end = start + _duration(st, start)
        if archive.backup_blocked(st, end):
            out.append(Backup(_key(st, start), FULL, start, end, FAILED, ARCHIVE_BROKEN, 0.0, True, True,
                              sp.backup_load))
            continue
        size = platform_disk.db_files_bytes(platform_state(st), start) * COMPRESS_RATIO
        out.append(Backup(_key(st, start), FULL, start, end, SUCCESS, "", size, True, True, sp.backup_load))
    return out


def _from_run(st, run: BackupRun) -> Backup:
    if run.size_gb is not None:
        size = run.size_gb * GIB
    else:
        size = platform_disk.db_files_bytes(platform_state(st), run.start) * COMPRESS_RATIO
        size = size if run.type == FULL else size * 0.06
    size = 0.0 if run.status == FAILED else size
    return Backup(_key(st, run.start), run.type, run.start, run.end, run.status, run.reason, size,
                  run.auto, False, run.load)


def _key(st, start: float) -> str:
    return hex32("backup", ids(st).seed, round(start, 3)) + BACKUP_SUFFIX


def all_backups(st) -> Tuple[Backup, ...]:
    """全部备份记录(含此刻之后才开始的派生备份,用的时候按时刻过滤),按开始时刻排序。"""
    def calc() -> Tuple[Backup, ...]:
        items = _nightly(st) + [_from_run(st, r) for r in spec(st).runs]
        return tuple(sorted(items, key=lambda b: b.start))
    return memo(st.model, ("plat-backups", st.local(0.0)), calc)


def backups_at(st, t: float) -> List[Backup]:
    """t 时刻平台上列得出来的备份:已开始、未过保留期(最近一次成功全量始终保留)。"""
    seen = [b for b in all_backups(st) if b.visible(t)]
    horizon = t - spec(st).policy.keep_days * DAY
    last_ok = last_full_success(st, t)
    return [b for b in seen if b.start >= horizon or b is last_ok]


def last_full_success(st, t: float) -> Optional[Backup]:
    done = [b for b in all_backups(st) if b.type == FULL and b.status_at(t) == SUCCESS]
    return done[-1] if done else None


def running_full(st, t: float) -> Optional[Backup]:
    return next((b for b in all_backups(st) if b.type == FULL and b.visible(t) and b.status_at(t) == RUNNING), None)


def host_load(st, node_name: str, t: float) -> Tuple[float, float, float]:
    """t 时刻在跑的备份在主节点主机上的额外负荷 (CPU %, 读 MB/s, 写 MB/s),几次重叠时相加。"""
    if node_name != primary_name(st):
        return 0.0, 0.0, 0.0
    hits = [b.load for b in all_backups(st) if b.loaded(t)]
    return (sum(x.cpu_pct for x in hits), sum(x.read_mbps for x in hits), sum(x.write_mbps for x in hits))


def load_breakpoints(st) -> List[float]:
    """备份负荷变化的时刻(各次有负荷的备份的开始与结束)。"""
    pts: List[float] = []
    for b in all_backups(st):
        if b.load is not None:
            pts.extend([b.start] + ([b.end] if b.end is not None else []))
    return pts


# -- 可恢复时间段 --------------------------------------------------------------------

def _gaps(st) -> List[Tuple[float, float]]:
    out = []
    for fn in ARCHIVE_GAPS:
        for a, b in fn(st):
            out.append((float(a), math.inf if b is None else float(b)))
    return sorted(out)


def restore_windows(st, t: float) -> List[Tuple[float, float]]:
    """t 时刻的可恢复时间段 [(起, 止)],按时间先后。"""
    fulls = [b for b in backups_at(st, t) if b.type == FULL and b.status_at(t) == SUCCESS]
    if not fulls:
        return []
    tail = t - ARCHIVE_DELAY_S
    archived = archive.restorable_until(st, t)
    tail = tail if archived is None else min(tail, archived)
    windows: List[Tuple[float, float]] = []
    lo = fulls[0].end
    for gap_a, gap_b in _gaps(st):
        if gap_a >= tail:
            break
        if lo is not None and gap_a > lo:
            windows.append((lo, gap_a))
        lo = next((b.end for b in fulls if gap_b <= b.start and b.end is not None), None)
    if lo is not None and lo < tail:
        windows.append((lo, tail))
    return windows
