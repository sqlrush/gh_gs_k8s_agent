"""平台自带巡检:巡检项常量表、巡检记录与逐项结果。

巡检记录由剧本 platform.inspection_records 给出:同一时刻(at)、同一任务名(task,默认 daily)的条目是同一次巡检;
统一环境给一次全部正常的日常巡检。每次巡检把全部巡检项都跑一遍:
  - 有派生规则的项按巡检时刻的平台曲线与状态判(主机 CPU 用户态 ≥ 70%、内存 ≥ 90%、磁盘 ≥ 80%、连接数使用率 ≥ 80%、
    动态内存 ≥ 90%、主备延迟 ≥ 1024 MB 或节点不在线、最长事务 ≥ 1 小时、等锁会话 ≥ 10、命中率 < 90%、
    最近 24 小时有失败的全量备份、节点状态异常、归档失败(世界 archive 一节)→ abnormal);
  - 剧本点名的项以剧本为准(result,detail 写进巡检结果);不在常量表里的项追加在后面(类别「诊断优化」)。
巡检耗时约 40 秒;记录 ID 是 UUID 形态。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .. import noise
from . import archive, platform_backup, platform_metrics
from .platform_changes import job_id
from .platform_nodes import ids, nodes, spec
from .platform_spec import InspectionSpec

NORMAL, ABNORMAL, FAILED = "normal", "abnormal", "failed"
DEFAULT_TASK = "daily"
RUN_SECONDS = (36.0, 12.0)
DAY = 86400.0
EXTRA_CATEGORY = "诊断优化"


@dataclass(frozen=True)
class ItemDef:
    key: str
    name: str
    category: str
    description: str
    metric: str = ""              # 判定用的平台指标(取各节点最大值)
    limit: Optional[float] = None
    low_is_bad: bool = False


ITEMS: Tuple[ItemDef, ...] = (
    ItemDef("os_cpu_usage", "CPU使用率", "系统资源", "检查各节点CPU用户使用率,超过70%巡检不通过。", "cpu_user_usage", 70.0),
    ItemDef("os_mem_usage", "内存使用率", "系统资源", "检查各节点内存使用率,超过90%巡检不通过。", "sys010_mem_usage", 90.0),
    ItemDef("os_disk_usage", "磁盘使用率", "系统资源", "检查各节点数据盘使用率,超过80%巡检不通过。", "sys065_disk_usage", 80.0),
    ItemDef("os_io_await", "磁盘IO时延", "系统资源", "检查各节点磁盘读时延,超过20ms巡检不通过。", "sys076_avg_disk_ms_per_read", 20.0),
    ItemDef("instance_status", "实例状态", "实例状态", "检查实例与各节点、组件状态是否正常。"),
    ItemDef("db_conn_usage", "连接数使用率", "数据库资源", "检查各节点连接数使用率,超过80%巡检不通过。", "rds144_online_ratio", 80.0),
    ItemDef("db_dynamic_mem", "动态内存使用率", "数据库资源", "检查各节点动态内存使用率,超过90%巡检不通过。",
            "rds114_dynamic_used_memory_usage", 90.0),
    ItemDef("db_replication", "主备复制状态", "数据库资源", "检查备节点复制状态与主备延迟,延迟超过1024MB巡检不通过。",
            "rds083_gaussv5_standby_delay", 1024.0),
    ItemDef("db_long_xact", "长事务", "数据库性能", "检查运行超过1小时的事务。", "rds190_long_running_transaction_exectime", 3600.0),
    ItemDef("db_lock_wait", "锁等待", "数据库性能", "检查等待锁的会话数,超过10个巡检不通过。", "rds195_gaussv5_locks_session", 10.0),
    ItemDef("db_buffer_hit", "缓冲区命中率", "数据库性能", "检查缓冲区命中率,低于90%巡检不通过。", "rds090_gaussv5_buffer_hit_ratio",
            90.0, True),
    ItemDef("db_deadlock", "死锁", "数据库性能", "检查近一个采集周期的死锁次数。", "rds091_gaussv5_deadlocks", 1.0),
    ItemDef("diag_slow_sql", "慢SQL", "诊断优化", "检查近24小时慢SQL数量与趋势。"),
    ItemDef("diag_stats", "统计信息", "诊断优化", "检查大表统计信息是否过期。"),
    ItemDef("backup_status", "备份状态", "备份恢复", "检查近24小时全量备份是否成功。"),
    ItemDef("archive_status", "归档状态", "备份恢复", "检查日志归档是否连续。"),
    ItemDef("audit_obs_backup", "审计日志备份至OBS", "安全审计", "检查审计日志是否开启备份至OBS。"),
)


@dataclass(frozen=True)
class ItemResult:
    item: ItemDef
    status: str
    result: str
    value: Optional[float]


@dataclass(frozen=True)
class Run:
    record_id: str
    task: str
    start: float
    end: float
    results: Tuple[ItemResult, ...]

    def count(self, status: str) -> int:
        return sum(1 for r in self.results if r.status == status)


def _metric_value(st, item: ItemDef, t: float) -> Optional[float]:
    vals = [platform_metrics.value_at(st, v.name, item.metric, t) for v in nodes(st, t) if v.up]
    vals = [x for x in vals if x is not None]
    if not vals:
        return None
    return min(vals) if item.low_is_bad else max(vals)


def _derived(st, item: ItemDef, t: float) -> Tuple[str, str, Optional[float]]:
    if item.key == "instance_status":
        bad = [v.name for v in nodes(st, t) if not v.healthy]
        return (ABNORMAL, "节点%s状态异常。巡检不通过" % "、".join(bad), None) if bad else (NORMAL, "实例与各节点状态正常。", None)
    if item.key == "backup_status":
        failed = [b for b in platform_backup.backups_at(st, t)
                  if b.type == platform_backup.FULL and t - DAY <= b.start and b.status_at(t) == platform_backup.FAILED]
        return (ABNORMAL, "近24小时有%d次全量备份失败。巡检不通过" % len(failed), None) if failed else \
            (NORMAL, "近24小时全量备份成功。", None)
    if item.key == "archive_status":
        return _archive(st, t)
    if not item.metric:
        return NORMAL, "检查通过。", None
    value = _metric_value(st, item, t)
    if value is None:
        return NORMAL, "检查通过。", None
    bad = value < item.limit if item.low_is_bad else value >= item.limit
    text = "%s:%.2f,阈值 %g。" % (item.name, value, item.limit)
    return (ABNORMAL, text + "巡检不通过", value) if bad else (NORMAL, text + "检查通过", value)


def _archive(st, t: float) -> Tuple[str, str, Optional[float]]:
    """归档状态:巡检时刻归档在失败就不通过,结果里写失败次数、最后失败的日志与最后成功归档的时刻。"""
    a = archive.status(st.model, t)
    if not a.failing:
        return NORMAL, "日志归档连续。", None
    spec = archive.spec_of(st.model.doc)
    why = ("原因:%s。" % spec.reason) if spec is not None and spec.reason else ""
    text = ("归档失败%d次,最后失败的日志%s,最后成功归档%s(%s)。%s巡检不通过"
            % (a.failed_count, a.last_failed_wal, a.last_archived_wal,
               st.local(a.last_archived_time).strftime("%Y-%m-%d %H:%M:%S"), why))
    return ABNORMAL, text, float(a.failed_count)


def _override(item: ItemDef, given: InspectionSpec, value: Optional[float]) -> ItemResult:
    default = {NORMAL: "检查通过。", ABNORMAL: "%s:检查不通过。" % item.name, FAILED: "巡检项执行失败。"}
    return ItemResult(item, given.result, given.detail or default[given.result], value)


def _run(st, task: str, at: float, given: List[InspectionSpec]) -> Run:
    by_name: Dict[str, InspectionSpec] = {g.item: g for g in given}
    results = []
    for item in ITEMS:
        status, text, value = _derived(st, item, at)
        hit = by_name.pop(item.name, None)
        results.append(_override(item, hit, value) if hit else ItemResult(item, status, text, value))
    for name, g in by_name.items():
        extra = ItemDef("custom_%s" % job_id(name)[:8], name, EXTRA_CATEGORY, name)
        results.append(_override(extra, g, None))
    seed = ids(st).seed
    end = at + RUN_SECONDS[0] + RUN_SECONDS[1] * noise.unit("plat-insp", seed, round(at, 3))
    return Run(job_id(seed, "inspection", task, round(at, 3)), task, at, end, tuple(results))


def runs_at(st, t: float) -> List[Run]:
    """t 时刻已完成的平台巡检(新的在前)。"""
    groups: Dict[Tuple[str, float], List[InspectionSpec]] = {}
    for g in spec(st).inspections:
        groups.setdefault((g.task or DEFAULT_TASK, g.at), []).append(g)
    out = [_run(st, task, at, given) for (task, at), given in groups.items() if at <= t]
    return sorted((r for r in out if r.end <= t), key=lambda r: -r.start)


def find_run(st, t: float, record_id: str) -> Optional[Run]:
    return next((r for r in runs_at(st, t) if r.record_id == str(record_id)), None)


def categories(run: Run) -> List[str]:
    seen: List[str] = []
    for r in run.results:
        if r.item.category not in seen:
            seen.append(r.item.category)
    return seen



def task_id(st, task: str = DEFAULT_TASK) -> str:
    """平台巡检任务 ID(每个任务名一个,周期执行)。"""
    return job_id(ids(st).seed, "inspection-task", task)
