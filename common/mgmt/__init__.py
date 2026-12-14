"""管控 API 适配层(v1.7.0,巡检镜像设计 §4.3):把经 GRMP 调来的平台 JSON 换成和白名单 SQL 结果同一口径的行。

    from common.mgmt import MgmtSession, alarms, metric_series
    s = MgmtSession(runner, data_ip, db_clock=profile)
    res = alarms(s)                       # MgmtResult:status / rows / note / source / fetched_at
    curve = metric_series(s, "2026-12-11 09:00:00", "2026-12-11 10:00:00", metrics=["cpu_usage"], node="primary")
    s.coverage()                          # 每个调过或想调的接口:ok / not_enabled / platform_error / timeout / bad_params / no_instance

高层函数统一签名 fn(s, start=None, end=None, **kw) -> MgmtResult,start / end 是数据库时钟字符串;
一律不抛「取数失败」类异常,失败写在 status 与 note 里并记进覆盖账本(result.py 说明了为什么)。
"""
from __future__ import annotations

from .alarms import alarm_counts, alarms
from .backups import backup_policy, backups, restorable_window
from .changes import operations, param_diff, param_history, tasks
from .instance import InstanceInfo, Node, instance_info, locate
from .inspections import platform_inspection_items, platform_inspections
from .metrics import metric_groups, metric_series
from .result import NO_INSTANCE, OK, STATUSES, Coverage, MgmtResult
from .session import MgmtSession
from .sqls import plan_bindings, slow_sql_detail, slow_sql_list, sql_patches, top_sql
from .topology import components, dr_status, ha_balance, hosts, storage_usage

__all__ = [
    "MgmtSession", "MgmtResult", "Coverage", "InstanceInfo", "Node", "OK", "NO_INSTANCE", "STATUSES", "locate",
    "instance_info", "components", "hosts", "ha_balance", "storage_usage", "dr_status",
    "alarms", "alarm_counts", "metric_groups", "metric_series",
    "top_sql", "slow_sql_list", "slow_sql_detail", "sql_patches", "plan_bindings",
    "tasks", "operations", "param_history", "param_diff",
    "backups", "backup_policy", "restorable_window", "platform_inspections", "platform_inspection_items",
]
