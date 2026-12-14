"""世界剧本的 platform: 一节 → 不可变的平台剧本(PlatformSpec)。写法错了当场报 WorldError,写清哪一项、哪个键、收到什么。

原则:能从库内状态派生的一律派生(曲线、会话、SQL、参数历史、可恢复时间段),这里只写库内推不出来的事。
完整写法与派生规则见 replay/PLATFORM.md;各键:

  platform:
    ids: {seed, project_id, instance_id, instance_name}              # model/platform_ids.py
    hosts:                         # 主机状态时间线(默认全程 normal);normal / fault(宕机)/ abnormal(在线但组件异常)
      - {node: dn_6002, status: [[start, normal], [T-5m, fault]]}
                                   # instances[].down_at 的节点没写时自动从 down_at 起 fault(down_mode: refused 为 abnormal)
    alarms:                        # 平台告警;status 不写:有 cleared 为 recovered,否则 active
      - {name: CPU使用率过高, severity: major, node: dn_6001, first: T-48m, cleared: T-30m, metric: cpu_usage,
         value: 93, threshold: 85}
    metrics:
      host_extra: [{node: dn_6001, from: T-20m, to: null, cpu_pct: 70, read_mbps: 420, write_mbps: 0}]
      disk: {capacity_gb: 4096, other_gb: 180}
    tasks: [{name: 修改参数模板, status: success, at: T-3h, end: T-2h58m, detail: {work_mem: [64MB, 4MB]}}]
    operations: [{at: D-2 16:12:40, user: ops_admin, action: 修改自动备份策略, result: success,
                  detail: {start_time: ["01:30-02:30", "09:30-10:30"]}}]
    backups:
      policy: {start_time: "09:30-10:30", keep_days: 7, period: "1,2,3,4,5,6,7", differential_period: 0,
               changed_at: D-2 16:12:40, previous_start_time: "01:30-02:30"}     # 改过窗口才写后两项
      nightly: true                # 按策略每晚自动全量备份(默认 true);同一天写了 runs 的以 runs 为准
      runs: [{type: full, start: D-1 01:30, end: D-1 01:58, status: failed, reason: 归档日志不连续}]
                                   # runs[].load: true(按 backups.load)或 {cpu_pct, read_mbps, write_mbps};不写不加主机负荷
      load: {cpu_pct: 6, read_mbps: 380, write_mbps: 0}     # 备份进程的主机负荷:派生的每晚备份按它(默认即此值)
    inspection_records: [{at: D0 06:00, item: 审计日志备份至OBS, result: abnormal}]
    dr: {peer: gauss-dr-01, type: stream, link: dn_6003}            # 可选:有跨区域容灾才写

时刻写法同世界其他各节(T-5m、D-2 16:12:40、start = 很久以前)。列表的叠加照 world.merge:带 name 的(alarms、tasks)
按 name 合并,要在统一环境的基础上追加同名项用 `alarms+:`。
"""
from __future__ import annotations

import dataclasses
import re
import threading
import weakref
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import timespec
from ..world import WorldError

SEVERITIES = ("critical", "major", "minor", "notice")
ALARM_STATES = ("active", "recovered", "cleared")
HOST_STATES = ("normal", "fault", "abnormal")
RUN_STATES = ("success", "failed", "running")
TASK_STATES = RUN_STATES
BACKUP_TYPES = ("full", "diff")
INSPECT_RESULTS = ("normal", "abnormal", "failed")
ALARM_TYPES = ("metric", "event", "system-metric", "system-event", "system")
START = "start"                    # 「很久以前」:时间线的起点
LONG_AGO = -400 * 86400.0
DEFAULT_POLICY_WINDOW = "01:30-02:30"
DEFAULT_KEEP_DAYS = 7
DEFAULT_PERIOD = "1,2,3,4,5,6,7"
_WINDOW = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")
_PERIOD = re.compile(r"^[1-7](,[1-7])*$")

_TOP = frozenset({"ids", "hosts", "alarms", "metrics", "tasks", "operations", "backups", "inspection_records", "dr"})
_HOST_KEYS = frozenset({"node", "status"})
_ALARM_KEYS = frozenset({"id", "name", "severity", "node", "first", "last", "cleared", "status", "metric", "value",
                         "threshold", "type", "category", "description", "remove"})
_EXTRA_KEYS = frozenset({"node", "from", "to", "cpu_pct", "read_mbps", "write_mbps"})
_DISK_KEYS = frozenset({"capacity_gb", "other_gb"})
_TASK_KEYS = frozenset({"id", "name", "status", "at", "end", "detail", "fail_reason", "user", "remove"})
_OP_KEYS = frozenset({"at", "user", "action", "result", "resource", "ip", "message", "detail"})
_POLICY_KEYS = frozenset({"start_time", "keep_days", "period", "differential_period", "changed_at",
                          "previous_start_time"})
_RUN_KEYS = frozenset({"type", "start", "end", "status", "reason", "size_gb", "auto", "load"})
_LOAD_KEYS = frozenset({"cpu_pct", "read_mbps", "write_mbps"})
DEFAULT_BACKUP_CPU_PCT, DEFAULT_BACKUP_READ_MBPS, DEFAULT_BACKUP_WRITE_MBPS = 6.0, 380.0, 0.0
_INSPECT_KEYS = frozenset({"at", "item", "result", "task", "detail"})
_DR_KEYS = frozenset({"peer", "type", "link", "rpo_threshold_s", "rto_threshold_s"})


@dataclass(frozen=True)
class HostLine:
    node: str
    points: Tuple[Tuple[float, str], ...]

    def status(self, t: float) -> str:
        cur = "normal"
        for at, val in self.points:
            if at <= t:
                cur = val
        return cur


@dataclass(frozen=True)
class AlarmSpec:
    name: str
    severity: str
    node: str
    first: float
    last: Optional[float]
    cleared: Optional[float]
    status: str
    metric: str = ""
    value: Optional[float] = None
    threshold: Optional[float] = None
    type: str = ""
    category: str = ""
    description: str = ""
    key: str = ""


@dataclass(frozen=True)
class HostExtra:
    node: str
    t0: float
    t1: Optional[float]
    cpu_pct: float = 0.0
    read_mbps: float = 0.0
    write_mbps: float = 0.0

    def on(self, t: float) -> bool:
        return self.t0 <= t and (self.t1 is None or t < self.t1)


@dataclass(frozen=True)
class DiskSpec:
    capacity_gb: Optional[float] = None
    other_gb: Optional[float] = None


@dataclass(frozen=True)
class TaskSpec:
    name: str
    status: str
    at: float
    end: Optional[float]
    detail: Mapping[str, Any] = field(default_factory=dict)
    fail_reason: str = ""
    user: str = ""
    key: str = ""


@dataclass(frozen=True)
class OperationSpec:
    at: float
    user: str
    action: str
    result: str = "success"
    resource: str = "instance"
    ip: str = ""
    message: str = ""
    detail: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BackupPolicy:
    start_time: str = DEFAULT_POLICY_WINDOW
    keep_days: int = DEFAULT_KEEP_DAYS
    period: str = DEFAULT_PERIOD
    differential_period: int = 0
    changed_at: Optional[float] = None       # 策略改过:改之前的夜里按 previous_start_time
    previous_start_time: str = ""

    def weekdays(self) -> Tuple[int, ...]:
        return tuple(int(x) for x in self.period.split(","))


@dataclass(frozen=True)
class BackupLoad:
    """备份进程在主节点主机上的负荷:CPU 百分比、读写吞吐(MB/s)。"""
    cpu_pct: float = DEFAULT_BACKUP_CPU_PCT
    read_mbps: float = DEFAULT_BACKUP_READ_MBPS
    write_mbps: float = DEFAULT_BACKUP_WRITE_MBPS


@dataclass(frozen=True)
class BackupRun:
    type: str
    start: float
    end: Optional[float]
    status: str
    reason: str = ""
    size_gb: Optional[float] = None
    auto: bool = True                        # 自动备份(策略触发);手动备份写 auto: false
    load: Optional[BackupLoad] = None        # 主机负荷:不写不加;load: true 按 backups.load


@dataclass(frozen=True)
class InspectionSpec:
    at: float
    item: str
    result: str
    task: str = ""
    detail: str = ""


@dataclass(frozen=True)
class DrSpec:
    peer: str
    type: str
    link: str
    rpo_threshold_s: float = 30.0
    rto_threshold_s: float = 300.0


@dataclass(frozen=True)
class PlatformSpec:
    hosts: Tuple[HostLine, ...] = ()
    alarms: Tuple[AlarmSpec, ...] = ()
    host_extra: Tuple[HostExtra, ...] = ()
    disk: DiskSpec = DiskSpec()
    tasks: Tuple[TaskSpec, ...] = ()
    operations: Tuple[OperationSpec, ...] = ()
    policy: BackupPolicy = BackupPolicy()
    nightly: bool = True
    runs: Tuple[BackupRun, ...] = ()
    backup_load: BackupLoad = BackupLoad()
    inspections: Tuple[InspectionSpec, ...] = ()
    dr: Optional[DrSpec] = None

    def host_status(self, node: str, t: float) -> str:
        line = next((h for h in self.hosts if h.node == node), None)
        return line.status(t) if line is not None else "normal"


# -- 校验小件 -----------------------------------------------------------------------

def _map(raw: Any, where: str, allowed: frozenset) -> Mapping[str, Any]:
    if not isinstance(raw, dict):
        raise WorldError("%s 必须是映射,收到 %r" % (where, raw))
    unknown = sorted(set(map(str, raw)) - allowed)
    if unknown:
        raise WorldError("%s 有认不出的键 %s(可写:%s)" % (where, ", ".join(unknown), ", ".join(sorted(allowed))))
    return raw


def _list(raw: Any, where: str) -> List[Any]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise WorldError("%s 必须是列表,收到 %r" % (where, raw))
    return raw


def _time(raw: Any, where: str, qc: Optional[str]) -> float:
    if raw == START:
        return LONG_AGO
    try:
        return timespec.at(raw, qc)
    except timespec.TimeSpecError as exc:
        raise WorldError("%s 时刻写法不对:%s" % (where, exc)) from exc


def _opt_time(raw: Any, where: str, qc: Optional[str]) -> Optional[float]:
    return None if raw is None else _time(raw, where, qc)


def _enum(raw: Any, where: str, choices: Sequence[str], default: Optional[str] = None) -> str:
    if raw is None and default is not None:
        return default
    if raw not in choices:
        raise WorldError("%s 须为 %s 之一,收到 %r" % (where, "/".join(choices), raw))
    return str(raw)


def _num(raw: Any, where: str, lo: float = 0.0, hi: float = float("inf"), default: Optional[float] = None) -> float:
    if raw is None and default is not None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not lo <= float(raw) <= hi:
        raise WorldError("%s 须为 %g–%g 的数,收到 %r" % (where, lo, hi, raw))
    return float(raw)


def _text(raw: Any, where: str, required: bool = True) -> str:
    if raw is None and not required:
        return ""
    if not isinstance(raw, (str, int, float)) or isinstance(raw, bool) or not str(raw).strip():
        raise WorldError("%s 须为非空文字,收到 %r" % (where, raw))
    return str(raw)


def _node(raw: Any, where: str, nodes: Sequence[str], required: bool = True) -> str:
    if raw is None and not required:
        return ""
    if raw not in nodes:
        raise WorldError("%s 须为世界里的节点名(%s),收到 %r" % (where, "/".join(nodes), raw))
    return str(raw)


# -- 各项 ---------------------------------------------------------------------------

def _hosts(raw: Any, qc: Optional[str], nodes: Sequence[str]) -> Tuple[HostLine, ...]:
    out = []
    for i, item in enumerate(_list(raw, "platform.hosts")):
        where = "platform.hosts[%d]" % i
        _map(item, where, _HOST_KEYS)
        node = _node(item.get("node"), where + ".node", nodes)
        pts = []
        for j, p in enumerate(_list(item.get("status"), where + ".status")):
            if not isinstance(p, list) or len(p) != 2:
                raise WorldError("%s.status[%d] 须写成 [时刻, 状态],收到 %r" % (where, j, p))
            pts.append((_time(p[0], "%s.status[%d]" % (where, j), qc),
                        _enum(p[1], "%s.status[%d] 的状态" % (where, j), HOST_STATES)))
        if not pts:
            raise WorldError("%s.status 至少写一个 [时刻, 状态]" % where)
        if any(b[0] < a[0] for a, b in zip(pts, pts[1:])):
            raise WorldError("%s.status 的时刻要按先后排" % where)
        out.append(HostLine(node, tuple(pts)))
    return tuple(out)


def _alarm(item: Any, where: str, qc: Optional[str], nodes: Sequence[str]) -> AlarmSpec:
    _map(item, where, _ALARM_KEYS)
    first = _time(item.get("first"), where + ".first", qc)
    cleared = _opt_time(item.get("cleared"), where + ".cleared", qc)
    last = _opt_time(item.get("last"), where + ".last", qc)
    status = _enum(item.get("status"), where + ".status", ALARM_STATES, "recovered" if cleared is not None else "active")
    if status == "active" and cleared is not None:
        raise WorldError("%s 写了 cleared 却标成 active:清除了的告警 status 写 recovered 或 cleared" % where)
    if status != "active" and cleared is None:
        raise WorldError("%s 的 status 是 %s,要写 cleared(恢复 / 清除的时刻)" % (where, status))
    for name, at in (("cleared", cleared), ("last", last)):
        if at is not None and at < first:
            raise WorldError("%s.%s 早于 first" % (where, name))
    metric = str(item.get("metric") or "")
    value = None if item.get("value") is None else _num(item["value"], where + ".value", -1e18, 1e18)
    if value is not None and not metric:
        raise WorldError("%s 写了 value 却没写 metric(数值要能和哪条曲线对上)" % where)
    return AlarmSpec(
        name=_text(item.get("name"), where + ".name"), severity=_enum(item.get("severity"), where + ".severity", SEVERITIES),
        node=_node(item.get("node"), where + ".node", nodes, required=False), first=first, last=last, cleared=cleared,
        status=status, metric=metric, value=value,
        threshold=None if item.get("threshold") is None else _num(item["threshold"], where + ".threshold", -1e18, 1e18),
        type=_enum(item.get("type"), where + ".type", ALARM_TYPES, "metric" if metric else "event"),
        category=str(item.get("category") or ""), description=str(item.get("description") or ""),
        key=str(item.get("id") or ""))


def _alarms(raw: Any, qc: Optional[str], nodes: Sequence[str]) -> Tuple[AlarmSpec, ...]:
    return tuple(_alarm(item, "platform.alarms[%d]" % i, qc, nodes)
                 for i, item in enumerate(_list(raw, "platform.alarms")) if not (isinstance(item, dict) and item.get("remove")))


def _metrics(raw: Any, qc: Optional[str], nodes: Sequence[str]) -> Tuple[Tuple[HostExtra, ...], DiskSpec]:
    raw = _map(raw or {}, "platform.metrics", frozenset({"host_extra", "disk"}))
    extras = []
    for i, item in enumerate(_list(raw.get("host_extra"), "platform.metrics.host_extra")):
        where = "platform.metrics.host_extra[%d]" % i
        _map(item, where, _EXTRA_KEYS)
        t0 = _time(item.get("from"), where + ".from", qc)
        t1 = _opt_time(item.get("to"), where + ".to", qc)
        if t1 is not None and t1 <= t0:
            raise WorldError("%s.to 要晚于 from" % where)
        extras.append(HostExtra(_node(item.get("node"), where + ".node", nodes), t0, t1,
                                _num(item.get("cpu_pct"), where + ".cpu_pct", 0, 100, 0.0),
                                _num(item.get("read_mbps"), where + ".read_mbps", 0, 1e6, 0.0),
                                _num(item.get("write_mbps"), where + ".write_mbps", 0, 1e6, 0.0)))
    disk = _map(raw.get("disk") or {}, "platform.metrics.disk", _DISK_KEYS)
    spec = DiskSpec(None if disk.get("capacity_gb") is None else _num(disk["capacity_gb"], "platform.metrics.disk.capacity_gb", 1),
                    None if disk.get("other_gb") is None else _num(disk["other_gb"], "platform.metrics.disk.other_gb", 0))
    return tuple(extras), spec


def _tasks(raw: Any, qc: Optional[str]) -> Tuple[TaskSpec, ...]:
    out = []
    for i, item in enumerate(_list(raw, "platform.tasks")):
        where = "platform.tasks[%d]" % i
        if isinstance(item, dict) and item.get("remove"):
            continue
        _map(item, where, _TASK_KEYS)
        at = _time(item.get("at"), where + ".at", qc)
        status = _enum(item.get("status"), where + ".status", TASK_STATES)
        end = _opt_time(item.get("end"), where + ".end", qc)
        if end is not None and (end < at or status == "running"):
            raise WorldError("%s.end 不能早于 at;running 的任务不写 end" % where)
        detail = item.get("detail") or {}
        if not isinstance(detail, dict):
            raise WorldError("%s.detail 必须是映射" % where)
        out.append(TaskSpec(_text(item.get("name"), where + ".name"), status, at, end, dict(detail),
                            str(item.get("fail_reason") or ""), str(item.get("user") or ""), str(item.get("id") or "")))
    return tuple(out)


def _operations(raw: Any, qc: Optional[str]) -> Tuple[OperationSpec, ...]:
    out = []
    for i, item in enumerate(_list(raw, "platform.operations")):
        where = "platform.operations[%d]" % i
        _map(item, where, _OP_KEYS)
        detail = item.get("detail") or {}
        if not isinstance(detail, dict):
            raise WorldError("%s.detail 必须是映射" % where)
        out.append(OperationSpec(_time(item.get("at"), where + ".at", qc), _text(item.get("user"), where + ".user"),
                                 _text(item.get("action"), where + ".action"),
                                 _enum(item.get("result"), where + ".result", ("success", "failed"), "success"),
                                 str(item.get("resource") or "instance"), str(item.get("ip") or ""),
                                 str(item.get("message") or ""), dict(detail)))
    return tuple(out)


def _window(raw: Any, where: str) -> str:
    window = str(raw)
    if not _WINDOW.match(window):
        raise WorldError("%s 须写成 HH:MM-HH:MM,收到 %r" % (where, window))
    return window


def _policy(raw: Any, qc: Optional[str]) -> BackupPolicy:
    raw = _map(raw or {}, "platform.backups.policy", _POLICY_KEYS)
    window = _window(raw.get("start_time", DEFAULT_POLICY_WINDOW), "platform.backups.policy.start_time")
    changed = _opt_time(raw.get("changed_at"), "platform.backups.policy.changed_at", qc)
    previous = raw.get("previous_start_time")
    if (changed is None) != (previous is None):
        raise WorldError("platform.backups.policy 的 changed_at 与 previous_start_time 要一起写(改动时刻与改动前的窗口)")
    previous = "" if previous is None else _window(previous, "platform.backups.policy.previous_start_time")
    period = str(raw.get("period", DEFAULT_PERIOD)).replace(" ", "")
    if not _PERIOD.match(period):
        raise WorldError("platform.backups.policy.period 须为 1–7 的逗号列表(周一到周日),收到 %r" % period)
    keep = int(_num(raw.get("keep_days"), "platform.backups.policy.keep_days", 1, 732, DEFAULT_KEEP_DAYS))
    diff = int(_num(raw.get("differential_period"), "platform.backups.policy.differential_period", 0, 1440, 0))
    return BackupPolicy(window, keep, period, diff, changed, previous)


def _load(raw: Any, where: str) -> BackupLoad:
    item = _map(raw, where, _LOAD_KEYS)
    return BackupLoad(_num(item.get("cpu_pct"), where + ".cpu_pct", 0, 100, DEFAULT_BACKUP_CPU_PCT),
                      _num(item.get("read_mbps"), where + ".read_mbps", 0, 1e6, DEFAULT_BACKUP_READ_MBPS),
                      _num(item.get("write_mbps"), where + ".write_mbps", 0, 1e6, DEFAULT_BACKUP_WRITE_MBPS))


def _run_load(raw: Any, where: str, shared: BackupLoad) -> Optional[BackupLoad]:
    """runs[].load:不写 / false 不加主机负荷;true 按 backups.load;映射另给(没写的项按默认值)。"""
    if raw is None or raw is False:
        return None
    if raw is True:
        return shared
    if isinstance(raw, dict):
        return _load(raw, where)
    raise WorldError("%s 须为 true / false 或 {cpu_pct, read_mbps, write_mbps},收到 %r" % (where, raw))


def _runs(raw: Any, qc: Optional[str], shared: BackupLoad = BackupLoad()) -> Tuple[BackupRun, ...]:
    out = []
    for i, item in enumerate(_list(raw, "platform.backups.runs")):
        where = "platform.backups.runs[%d]" % i
        _map(item, where, _RUN_KEYS)
        start = _time(item.get("start"), where + ".start", qc)
        status = _enum(item.get("status"), where + ".status", RUN_STATES)
        end = _opt_time(item.get("end"), where + ".end", qc)
        if status == "running" and end is not None:
            raise WorldError("%s 是 running,不写 end" % where)
        if status != "running" and (end is None or end <= start):
            raise WorldError("%s 是 %s,要写晚于 start 的 end" % (where, status))
        size = None if item.get("size_gb") is None else _num(item["size_gb"], where + ".size_gb", 0)
        auto = item.get("auto", True)
        if not isinstance(auto, bool):
            raise WorldError("%s.auto 须为 true / false" % where)
        out.append(BackupRun(_enum(item.get("type"), where + ".type", BACKUP_TYPES, "full"), start, end, status,
                             str(item.get("reason") or ""), size, auto, _run_load(item.get("load"), where + ".load",
                                                                                  shared)))
    return tuple(sorted(out, key=lambda r: r.start))


def _backups(raw: Any, qc: Optional[str]) -> Tuple[BackupPolicy, bool, Tuple[BackupRun, ...], BackupLoad]:
    raw = _map(raw or {}, "platform.backups", frozenset({"policy", "runs", "nightly", "load"}))
    nightly = raw.get("nightly", True)
    if not isinstance(nightly, bool):
        raise WorldError("platform.backups.nightly 须为 true / false")
    shared = _load(raw["load"], "platform.backups.load") if raw.get("load") is not None else BackupLoad()
    return _policy(raw.get("policy"), qc), nightly, _runs(raw.get("runs"), qc, shared), shared


def _inspections(raw: Any, qc: Optional[str]) -> Tuple[InspectionSpec, ...]:
    out = []
    for i, item in enumerate(_list(raw, "platform.inspection_records")):
        where = "platform.inspection_records[%d]" % i
        _map(item, where, _INSPECT_KEYS)
        out.append(InspectionSpec(_time(item.get("at"), where + ".at", qc), _text(item.get("item"), where + ".item"),
                                  _enum(item.get("result"), where + ".result", INSPECT_RESULTS),
                                  str(item.get("task") or ""), str(item.get("detail") or "")))
    return tuple(out)


def _dr(raw: Any, nodes: Sequence[str]) -> Optional[DrSpec]:
    if raw is None:
        return None
    raw = _map(raw, "platform.dr", _DR_KEYS)
    return DrSpec(_text(raw.get("peer"), "platform.dr.peer"), str(raw.get("type") or "stream"),
                  _node(raw.get("link"), "platform.dr.link", nodes),
                  _num(raw.get("rpo_threshold_s"), "platform.dr.rpo_threshold_s", 0, 86400, 30.0),
                  _num(raw.get("rto_threshold_s"), "platform.dr.rto_threshold_s", 0, 86400, 300.0))


def _check_ids(raw: Any) -> None:
    """platform.ids 的写法校验只有一份规则,在 model/platform_ids.check_ids(取值也由它生成与使用)。"""
    from . import platform_ids      # 同包模块,放在函数里:platform_ids 依赖 world,本模块在世界载入时就要用
    platform_ids.check_ids(raw)


def parse(raw: Any, question_clock: Optional[str], nodes: Sequence[str]) -> PlatformSpec:
    """platform 一节(合并后)→ PlatformSpec。nodes 是世界里的节点名(dn_6001 …)。"""
    sect = _map(raw or {}, "platform", _TOP)
    _check_ids(sect.get("ids"))
    extras, disk = _metrics(sect.get("metrics"), question_clock, nodes)
    policy, nightly, runs, backup_load = _backups(sect.get("backups"), question_clock)
    return PlatformSpec(
        hosts=_hosts(sect.get("hosts"), question_clock, nodes), alarms=_alarms(sect.get("alarms"), question_clock, nodes),
        host_extra=extras, disk=disk, tasks=_tasks(sect.get("tasks"), question_clock),
        operations=_operations(sect.get("operations"), question_clock), policy=policy, nightly=nightly, runs=runs,
        backup_load=backup_load,
        inspections=_inspections(sect.get("inspection_records"), question_clock), dr=_dr(sect.get("dr"), nodes))


def _with_down_hosts(sp: PlatformSpec, instances: Sequence[Any]) -> PlatformSpec:
    """instances[].down_at(备库从此不可达):platform.hosts 没写这个节点的,主机从 down_at 起 fault(宕机,
    down_mode: refused 时是 abnormal:主机在、库进程没了);写了的,down_at 之后不能再是 normal。"""
    lines = list(sp.hosts)
    for inst in instances:
        if getattr(inst, "down_at", None) is None:
            continue
        line = next((h for h in lines if h.node == inst.node_name), None)
        if line is None:
            status = "abnormal" if inst.down_mode == "refused" else "fault"
            lines.append(HostLine(inst.node_name, ((inst.down_at, status),)))
            continue
        later = [at for at, val in line.points if at > inst.down_at and val == "normal"]
        if line.status(inst.down_at) == "normal" or later:
            raise WorldError("platform.hosts 里 %s 在 down_at 之后还是 normal(实例 %s 从 down_at 起不可达)"
                             % (inst.node_name, inst.name))
    return dataclasses.replace(sp, hosts=tuple(lines))


def parse_doc(doc: Any) -> PlatformSpec:
    """WorldDoc → PlatformSpec(world.compile_doc 载入时调一次做校验;模型侧经 spec_for 缓存)。"""
    sp = parse(doc.raw.get("platform"), doc.question_clock, [i.node_name for i in doc.instances])
    return _with_down_hosts(sp, doc.instances)


_CACHE: "weakref.WeakKeyDictionary[Any, PlatformSpec]" = weakref.WeakKeyDictionary()
_LOCK = threading.Lock()


def spec_for(model: Any) -> PlatformSpec:
    """本世界的平台剧本(model 是 WorldModel;按对象缓存,世界释放了缓存跟着走)。"""
    with _LOCK:
        hit = _CACHE.get(model)
    if hit is not None:
        return hit
    spec = parse_doc(model.doc)
    with _LOCK:
        _CACHE[model] = spec
    return spec


def node_names(model: Any) -> Dict[str, str]:
    """节点名 → 世界里的实例名。"""
    return {i.node_name: i.name for i in model.doc.instances}
