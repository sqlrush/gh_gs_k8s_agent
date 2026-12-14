"""平台的变更记录:任务中心、操作日志、参数模板的修改历史与实例参数差异。

任务 = 剧本 platform.tasks + 由备份记录派生的备份任务(每晚自动备份、剧本写的 runs 各一条)。
  任务名照平台风格给英文名(NAME_MAP;认不出的原样给);状态 Running / Completed / Failed;
  进行中的进度按已用时长 ÷ 30 分钟估,最多 95%。
操作日志 = 剧本 platform.operations;操作名照平台风格给(TRACE_MAP),结果 normal / warning。
参数(世界 params 是实例配置文件里的值,param_changes 按时刻生效):
  - param_changes 的 via 决定这次改动平台知不知道:platform = 在平台上改参数模板并应用(进修改历史,平台值与实例值一起变);
    sql = 绕过平台直接改(ALTER SYSTEM、改配置文件,只改实例值,于是出现在「实例参数差异」里)。
    不写 via:实例级、不限定某台实例的改动按 platform;写了 instance: 只改某一台的按 sql(平台模板对整个实例生效,
    改不出单台不同);库级 / 账号级覆盖(scope 为 database / role)不归参数模板管,两边都不出现。
  - 平台值 = 世界 params + 时刻不晚于 t 的 via: platform 改动;实例值 = 该节点 identity.params_at(t)。
  - 显示:内存类参数(单位 kB / 8kB / MB)按平台习惯写成 64MB、16GB,能整除才换,否则写 kB;其余照原值。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from . import platform_backup, platform_time
from .platform_ids import hex32
from .platform_nodes import ids, spec, uuid_of

RUNNING, COMPLETED, FAILED = "Running", "Completed", "Failed"
TASK_EXPECTED_S = 1800.0
TASK_MAX_RUNNING_PCT = 95
VIA_PLATFORM, VIA_SQL = "platform", "sql"
MEM_UNITS = {"kB": 1, "8kB": 8, "MB": 1024}
NAME_MAP = {
    "修改参数模板": "ApplyGaussDBV5Configuration", "应用参数模板": "ApplyGaussDBV5Configuration",
    "修改实例参数": "ApplyGaussDBV5Configuration", "全量备份": "CreateGaussDBV5AutoBackup",
    "自动全量备份": "CreateGaussDBV5AutoBackup", "手动备份": "CreateGaussDBV5ManualBackup",
    "差量备份": "CreateGaussDBV5DifferentialBackup", "重启实例": "RestartGaussDBV5Instance",
    "主备切换": "SwitchoverGaussDBV5Instance", "修改自动备份策略": "ModifyGaussDBV5BackupPolicy",
    "重置密码": "ResetGaussDBV5Password", "磁盘扩容": "EnlargeGaussDBV5Volume", "修改实例名称": "RenameGaussDBV5Instance",
    "添加标签": "TagGaussDBV5Instance", "日志推送持久化": "ModifyGaussDBV5LogPersistence",
    "修改实例备注": "ModifyGaussDBV5InstanceAlias",
}
TRACE_MAP = {
    "登录": "loginForOpenApi", "修改自动备份策略": "setBackupPolicy", "修改参数模板": "updateConfiguration",
    "应用参数模板": "applyConfiguration", "重置密码": "resetPassword", "手动备份": "createBackup",
    "重启实例": "restartInstance", "主备切换": "switchover", "添加标签": "createInstanceTag",
    "修改实例名称": "modifyInstanceName", "下载巡检报告": "exportInspectionReport", "创建巡检任务": "createInspectionTask",
    "修改实例备注": "modifyInstanceAlias",
}


# -- 任务 ------------------------------------------------------------------------------

@dataclass(frozen=True)
class Task:
    job_id: str
    name: str                 # 平台任务名(英文)
    label: str                # 剧本里写的名字
    start: float
    end: Optional[float]
    final: str                # success / failed / running
    fail_reason: str = ""
    detail: Mapping[str, Any] = field(default_factory=dict)
    user: str = ""

    def status_at(self, t: float) -> str:
        if self.end is None or self.end > t:
            return RUNNING
        return FAILED if self.final == "failed" else COMPLETED

    def progress_at(self, t: float) -> str:
        status = self.status_at(t)
        if status == COMPLETED:
            return "100"
        if status == FAILED:
            return ""
        return str(min(TASK_MAX_RUNNING_PCT, int((t - self.start) / TASK_EXPECTED_S * 100)))

    def ended_at(self, t: float) -> Optional[float]:
        return self.end if self.end is not None and self.end <= t else None


def job_id(*parts: object) -> str:
    """平台任务 ID:UUID 形态(平台响应示例的写法)。"""
    return uuid_of("job", *parts)


def platform_name(label: str) -> str:
    return NAME_MAP.get(label, label)


def _backup_task(st, b: platform_backup.Backup) -> Task:
    if b.type == platform_backup.DIFF:
        label = "差量备份"
    else:
        label = "自动全量备份" if b.auto else "手动备份"
    final = {"success": "success", "failed": "failed"}.get(b.status, "running")
    return Task(job_id(ids(st).seed, "backup", b.key), platform_name(label), label, b.start, b.end, final, b.reason)


def all_tasks(st) -> List[Task]:
    seed = ids(st).seed
    out = [Task(x.key or job_id(seed, "task", x.name, round(x.at, 3)), platform_name(x.name), x.name, x.at, x.end,
                x.status, x.fail_reason, platform_time.shown_detail(st, dict(x.detail)), x.user)
           for x in spec(st).tasks]
    out += [_backup_task(st, b) for b in platform_backup.all_backups(st)]
    return out


def tasks_at(st, t: float) -> List[Task]:
    """t 时刻任务中心里的任务(已创建的),新的在前。"""
    return sorted((x for x in all_tasks(st) if x.start <= t), key=lambda x: (-x.start, x.job_id))


# -- 操作日志 ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Operation:
    at: float
    user: str
    trace_name: str
    label: str
    rating: str               # normal / warning
    resource_type: str
    resource_id: str
    resource_name: str
    source_ip: str
    message: str
    detail: Mapping[str, Any]


def _source_ip(seed: str, user: str) -> str:
    h = int(hex32("op-ip", seed, user), 16)
    return "10.20.%d.%d" % (8 + h % 4, 20 + (h >> 8) % 200)


def operations_at(st, t: float) -> List[Operation]:
    """t 时刻操作日志里的记录(已发生的),新的在前。"""
    pid = ids(st)
    out = []
    for op in spec(st).operations:
        if op.at > t:
            continue
        is_user = op.resource == "user"
        out.append(Operation(op.at, op.user, TRACE_MAP.get(op.action, op.action), op.action,
                             "normal" if op.result == "success" else "warning", op.resource,
                             hex32("user", pid.seed, op.user) if is_user else pid.instance_id,
                             op.user if is_user else pid.instance_name, op.ip or _source_ip(pid.seed, op.user),
                             op.message, platform_time.shown_detail(st, dict(op.detail))))
    return sorted(out, key=lambda o: -o.at)


# -- 参数 ------------------------------------------------------------------------------

@dataclass(frozen=True)
class ParamEdit:
    at: float
    name: str
    old: str
    new: str
    via: str
    instance: str


def _edits(st) -> List[ParamEdit]:
    """param_changes 里实例级的改动(按时刻),带 via 与改动前的值。"""
    ident = st.model.identity
    raws = st.model.doc.section("param_changes") or []
    out = []
    for ch, raw in zip(ident.changes, raws):
        if ch.scope != "instance":
            continue
        via = str((raw or {}).get("via") or (VIA_SQL if ch.instance else VIA_PLATFORM))
        target = ch.instance or st.model.doc.primary().name
        old = ident.params_at(ch.at - 1e-6, target).get(ch.name, "")
        out.append(ParamEdit(ch.at, ch.name, old, ch.value, via, ch.instance))
    return sorted(out, key=lambda e: e.at)


def param_history(st, t: float) -> List[ParamEdit]:
    """平台参数模板的修改历史(via: platform 的,不晚于 t),新的在前。"""
    return sorted((e for e in _edits(st) if e.via == VIA_PLATFORM and e.at <= t), key=lambda e: -e.at)


def platform_values(st, t: float) -> Dict[str, str]:
    out = dict(st.model.identity.params)
    for e in _edits(st):
        if e.via == VIA_PLATFORM and e.at <= t:
            out[e.name] = e.new
    return out


def differences(st, t: float) -> List[Tuple[str, str, str]]:
    """实例参数差异 [(参数名, 实例实际值, 平台值)]:任一节点的实际值与平台值不同即列出(取第一个不同的节点)。"""
    plat = platform_values(st, t)
    local = {k for per in (st.model.identity.inst_params or {}).values() for k in per}
    names = sorted({e.name for e in _edits(st) if e.at <= t} | local)
    out = []
    for name in names:
        for inst in st.model.doc.instances:
            actual = st.model.identity.params_at(t, inst.name).get(name, "")
            if actual != plat.get(name, ""):
                out.append((name, display(st, name, actual), display(st, name, plat.get(name, ""))))
                break
    return out


def unit_of(st, name: str) -> str:
    return str((st.model.identity.meta.get(name) or {}).get("unit") or "")


def display(st, name: str, raw: str) -> str:
    """参数值的平台写法:内存类参数换成 MB / GB(整除才换),其余照原值。"""
    unit = unit_of(st, name)
    if unit not in MEM_UNITS or not str(raw).lstrip("-").isdigit():
        return str(raw)
    kb = int(raw) * MEM_UNITS[unit]
    if kb > 0 and kb % (1024 * 1024) == 0:
        return "%dGB" % (kb // (1024 * 1024))
    if kb > 0 and kb % 1024 == 0:
        return "%dMB" % (kb // 1024)
    return "%dkB" % kb


def to_kb(text: str) -> Optional[float]:
    """平台写法的内存值 → kB(一致性检查用);不是内存写法返回 None。"""
    s = str(text).strip()
    for suffix, factor in (("GB", 1024 * 1024), ("MB", 1024), ("kB", 1)):
        if s.endswith(suffix) and s[:-len(suffix)].isdigit():
            return float(s[:-len(suffix)]) * factor
    return None


# -- 参数模板 ------------------------------------------------------------------------

TEMPLATE_SUFFIX = "pr14"
DEFAULT_TEMPLATE_NAME = "Default-GaussDB-Centralized-HA"


@dataclass(frozen=True)
class Template:
    config_id: str
    name: str
    user_defined: bool


def templates(st) -> Tuple[Template, Template]:
    """(系统默认模板, 本实例在用的自定义模板)。修改历史记在自定义模板上;实例列表不给模板 ID,
    要先查模板列表(自定义模板名 = 实例名 + "-params")或模板应用记录。"""
    pid = ids(st)
    default = Template(hex32("config-default", pid.seed) + TEMPLATE_SUFFIX, DEFAULT_TEMPLATE_NAME, False)
    custom = Template(hex32("config", pid.seed) + TEMPLATE_SUFFIX, pid.instance_name + "-params", True)
    return default, custom
