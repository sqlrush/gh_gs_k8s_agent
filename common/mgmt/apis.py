"""核心 33 个管控 API 的登记名、人话来源,以及 G / T 两平台同名接口的取用顺序(巡检镜像设计 §4.4 表)。

**取用顺序。** §4.4 表里标「G/T」的,两个平台都有同名接口:先用 GaussDB 管理面的,本环境没开通再用 TPOPS 的
(两者返回同一类事实,字段名基本一致,适配层按同一口径扁平化)。只标 G 或 T 的只有一个来源。
登记名与 agent/scripts/registry/api/ 下的文件一一对应;来源写进正文的「数据出处」,所以要像人话。
"""
from __future__ import annotations

from typing import Dict, Tuple

G, T = "gaussdb", "tpops"

# 实例与节点
G_INSTANCES = "api.gaussdb.instance.list"
T_INSTANCES = "api.tpops.instance.list"
G_COMPONENTS = "api.gaussdb.instance.components"
T_COMPONENTS = "api.tpops.instance.components"
T_HOSTS = "api.tpops.host.list"
G_HA_BALANCE = "api.gaussdb.instance.ha_balance"
G_VOLUME = "api.gaussdb.instance.volume_usage"
# 容灾
G_DR = "api.gaussdb.dr.monitor"
T_DR = "api.tpops.dr.monitor"
# 告警与监控
T_ALARMS = "api.tpops.alarm.records"
T_ALARM_COUNTS = "api.tpops.alarm.counts"
T_METRICS = "api.tpops.monitor.metrics"
T_METRIC_GROUPS = "api.tpops.monitor.metric_groups"
# SQL
T_TOPSQL = "api.tpops.topsql.list"
G_SLOW_LIST = "api.gaussdb.slowsql.list"
T_SLOW_LIST = "api.tpops.slowsql.list"
G_SLOW_DETAIL = "api.gaussdb.slowsql.detail"
T_SLOW_DETAIL = "api.tpops.slowsql.detail"
G_SQL_PATCH = "api.gaussdb.sql_patch.list"
T_SQL_PATCH = "api.tpops.sql_patch.list"
G_PLAN_BINDINGS = "api.gaussdb.plan.bindings"
# 变化
G_TASKS = "api.gaussdb.task.list"
T_OPERATIONS = "api.tpops.audit.operations"
G_PARAM_HISTORY = "api.gaussdb.config.change_history"
G_PARAM_DIFF = "api.gaussdb.config.instance_difference"
# 备份
G_BACKUPS = "api.gaussdb.backup.list"
T_BACKUPS = "api.tpops.backup.list"
G_RESTORE = "api.gaussdb.backup.restore_windows"
T_RESTORE = "api.tpops.backup.restore_windows"
# 平台巡检
G_INSPECTIONS = "api.gaussdb.inspection.records"
T_INSPECTIONS = "api.tpops.inspection.records"
G_INSPECTION_ITEMS = "api.gaussdb.inspection.item_results"
T_INSPECTION_ITEMS = "api.tpops.inspection.item_results"

_TITLES: Dict[str, str] = {
    G_INSTANCES: "查询数据库实例列表", T_INSTANCES: "查询数据库实例列表",
    G_COMPONENTS: "查询实例的组件列表", T_COMPONENTS: "获取实例组件列表",
    T_HOSTS: "查询主机列表", G_HA_BALANCE: "查询实例主备平衡状态", G_VOLUME: "查询实例存储空间使用信息",
    G_DR: "查询容灾集群监控状态", T_DR: "查询实例容灾监控实时状态",
    T_ALARMS: "告警结果列表", T_ALARM_COUNTS: "告警数量查询",
    T_METRICS: "查询监控指标", T_METRIC_GROUPS: "查询监控指标分组",
    T_TOPSQL: "获取 TopSql", G_SLOW_LIST: "查询慢 SQL 列表", T_SLOW_LIST: "查询慢 SQL 集合",
    G_SLOW_DETAIL: "查询慢 SQL 详情", T_SLOW_DETAIL: "查询慢 SQL 详情",
    G_SQL_PATCH: "查询 SQL PATCH", T_SQL_PATCH: "查询 SQL Patch", G_PLAN_BINDINGS: "查询 SQL 执行计划绑定情况",
    G_TASKS: "查询任务列表", T_OPERATIONS: "查询操作日志",
    G_PARAM_HISTORY: "查询参数模板的修改历史", G_PARAM_DIFF: "对比实例参数差异",
    G_BACKUPS: "查询备份列表", T_BACKUPS: "查询备份列表",
    G_RESTORE: "查询可恢复时间段", T_RESTORE: "查询可恢复时间段",
    G_INSPECTIONS: "查询巡检记录", T_INSPECTIONS: "查询巡检记录",
    G_INSPECTION_ITEMS: "巡检项执行详情", T_INSPECTION_ITEMS: "巡检项执行详情",
}
CORE: Tuple[str, ...] = tuple(sorted(_TITLES))

# 辅助接口(不在核心 33 个里):实例列表不给参数模板 id,查参数修改历史前用它们找本实例的模板(config_lookup.py)
G_CONFIG_TEMPLATES = "api.gaussdb.config.templates"
G_CONFIG_APPLIED = "api.gaussdb.config.applied_history"
# 非核心:自动备份策略(备份窗口、周期、保留天数、限速),解释「备份为什么在这个时段跑」
G_BACKUP_POLICY = "api.gaussdb.backup.policy"
T_BACKUP_POLICY = "api.tpops.backup.policy"

# §4.4 表里 G/T 都有的:前者未开通才用后者
PREFER: Dict[str, Tuple[str, ...]] = {
    "instances": (G_INSTANCES, T_INSTANCES),
    "components": (G_COMPONENTS, T_COMPONENTS),
    "dr": (G_DR, T_DR),
    "slow_list": (G_SLOW_LIST, T_SLOW_LIST),
    "slow_detail": (G_SLOW_DETAIL, T_SLOW_DETAIL),
    "sql_patch": (G_SQL_PATCH, T_SQL_PATCH),
    "backups": (G_BACKUPS, T_BACKUPS),
    "backup_policy": (G_BACKUP_POLICY, T_BACKUP_POLICY),
    "restore": (G_RESTORE, T_RESTORE),
    "inspections": (G_INSPECTIONS, T_INSPECTIONS),
    "inspection_items": (G_INSPECTION_ITEMS, T_INSPECTION_ITEMS),
}


def product(api: str) -> str:
    parts = str(api).split(".")
    return parts[1] if len(parts) > 2 else ""


def platform_label(api: str) -> str:
    return {G: "GaussDB 管理面", T: "TPOPS"}.get(product(api), "管控平台")


def source(api: str, title: str = "") -> str:
    """人话来源,如「TPOPS 查询监控指标」。不在核心表里的接口用登记的 title,再没有就用登记名。"""
    name = _TITLES.get(api) or title
    return "%s %s" % (platform_label(api), name) if name else api
