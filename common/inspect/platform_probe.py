"""第 1 轮库外一路:管控平台探查(设计 §3.3 表「库外」列)。

依次调实例身份、组件、主备平衡、主机、近 24 小时告警与告警数、存储水位、最近一次平台巡检及其检查项,
每个结果换成一条 Fact(source=api:<登记名>,本次实测),写进台账和首诊回执的「平台发现」。
按触发补的几组(变更类、主机级告警、口径不一致、日检)与第 4 轮的补采调哪些、用什么时间窗见 probe_plan.py;
模型按需取平台数据(record -- platform)见 platform_record.py。三处都在这里换成事实、同一口径记账。

**为什么顺序调而不并行。** 平台限流并发上限 2,而第 1 轮里告警核实那一路也会用同一个 MgmtSession 调接口;
这一路再自己开并发,很容易撞限流反而更慢。每调一个之前看一眼剩余时间,不够就不再发新调用,如实记成「没调」。

**降级。** 适配层失败不抛异常(MgmtResult.status 说明原因);这里再兜一层:适配函数万一抛了异常,
也只记成这一项没查成,不让整轮取证崩掉。没开通、平台报错、超时一律不当作「正常」,由 MgmtSession.coverage()
写进「查不了的部分」。
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import re
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from . import metric_units
from .facts import SLOT_CHANGE, SLOT_OBJECT, SLOT_PHENOMENON, SLOT_SCOPE, Fact, FactError

MAX_LISTED = 3                 # 摘要里最多点名几行(其余只给条数)
MAX_VALUE_ROWS = 5             # 写进台账 values 的行数上限
MAX_CELL_CHARS = 160           # 单元格文字上限(告警描述、巡检结论可能很长)
CALL_FLOOR_S = 3.0             # 剩余时间不足这么多就不再发新调用
SKIPPED_NOTE = "时间不够，本次没调"
ADAPTER_ERROR = "适配层异常"
_DB_TIME = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
# 行里的事件时刻(告警最近 / 首次触发、平台巡检与慢 SQL 开始结束、任务创建与结束、备份起止、操作发生、参数修改、
# TopSQL 采样)。可恢复区间(restorable_window)的 start/end_time 是区间不是事件,字段名与上面重名:
# 它单独按「此刻快照」取时刻(_SNAPSHOT_PROBES:不记事件时刻),摘要里写最近可恢复到哪一刻、离取数时刻多久
_EVENT_KEYS = ("last_alarm_time", "start_time", "first_alarm_time", "created_at", "ended_at", "occur_time",
               "updated_at", "time", "finish_time", "begin_time", "end_time")


@dataclasses.dataclass(frozen=True)
class Probe:
    name: str                  # common.mgmt 里的高层函数名
    slot: str


PROBES: Tuple[Probe, ...] = (
    Probe("instance_info", SLOT_OBJECT),
    Probe("components", SLOT_OBJECT),
    Probe("ha_balance", SLOT_OBJECT),
    Probe("hosts", SLOT_OBJECT),
    Probe("alarms", SLOT_PHENOMENON),
    Probe("alarm_counts", SLOT_PHENOMENON),
    Probe("storage_usage", SLOT_PHENOMENON),
    Probe("platform_inspections", SLOT_PHENOMENON),
    Probe("platform_inspection_items", SLOT_PHENOMENON),
)

# 变化槽的库外数据:参数修改历史、任务、操作日志。变更类巡检第 1 轮就探(probe_plan.py),
# 第 4 轮缺变化槽或根因缺库外来源时补调(checkflow.py)。参数修改历史排最前:变更后巡检最常问的就是它
CHANGE_PROBES: Tuple[Probe, ...] = (Probe("param_history", SLOT_CHANGE), Probe("tasks", SLOT_CHANGE),
                                    Probe("operations", SLOT_CHANGE))
# 范围槽的库外数据:平台 TopSql 与慢 SQL(第 4 轮缺范围槽,或与语句有关的根因缺库外来源时补调)
SCOPE_PROBES: Tuple[Probe, ...] = (Probe("top_sql", SLOT_SCOPE), Probe("slow_sql_list", SLOT_SCOPE))
# 第 4 轮补采的库外数据,按槽(字典顺序即补调顺序:变化在前)
SUPPLEMENTS: Dict[str, Tuple[Probe, ...]] = {SLOT_CHANGE: CHANGE_PROBES, SLOT_SCOPE: SCOPE_PROBES}
MAX_GENERIC_KEYS = 4
# 没有事件时刻的:可恢复时间段的时刻是区间端点、备份策略是配置(窗口是钟点段)。事实只记取数时刻(values.fetched_at),
# 不记事件时刻,不参与时间窗内外判断;可恢复时间段另在摘要里写恢复缺口
_SNAPSHOT_PROBES = ("restorable_window", "backup_policy")
_GAP_PROBES = ("restorable_window",)


@dataclasses.dataclass(frozen=True)
class Outcome:
    """一个探查项的结果:取到了就有 fact;没取到 fact 为 None,note 说明原因。"""
    probe: str
    api: str
    status: str
    source: str = ""
    note: str = ""
    fact: Optional[Fact] = None
    called: bool = True        # 适配函数真的调了(不论成败);时间不够、没有管控会话而没调的为 False

    @property
    def ok(self) -> bool:
        return self.fact is not None

    def unchecked_line(self) -> str:
        """「查不了的部分」里的一行,与覆盖账本同一写法:来源(登记名):原因。"""
        head = "%s(%s)" % (self.source, self.api) if self.source else self.api
        return "%s:%s" % (head, self.note or self.status)


@dataclasses.dataclass(frozen=True)
class ProbeResult:
    outcomes: Tuple[Outcome, ...] = ()

    @property
    def facts(self) -> Tuple[Fact, ...]:
        return tuple(o.fact for o in self.outcomes if o.fact is not None)

    @property
    def failed(self) -> Tuple[Outcome, ...]:
        return tuple(o for o in self.outcomes if o.fact is None)

    @property
    def called(self) -> Tuple[str, ...]:
        """真的调过的探查项(去重,按调用顺序):check 据此不重复补调。"""
        return tuple(dict.fromkeys(o.probe for o in self.outcomes if o.called))

    def merged(self, other: "ProbeResult") -> "ProbeResult":
        return ProbeResult(self.outcomes + other.outcomes)

    def lines(self) -> List[str]:
        """首诊回执「平台发现」:来源:摘要。变化槽里有记录的排最前(回执超长时按条数截,改了什么最该留下),
        其次是关键读数(存储空间、可恢复时间段、备份、告警记录 —— 日检要报的数),再是变化槽的空结果,其余按调用顺序。"""
        found = sorted((o for o in self.outcomes if o.fact is not None), key=_line_rank)
        return ["%s：%s" % (o.source or o.api, o.fact.summary) for o in found]


KEY_READINGS = ("storage_usage", "restorable_window", "backups", "alarms")


def _line_rank(outcome: Outcome) -> int:
    fact = outcome.fact
    if fact is not None and fact.slot == SLOT_CHANGE and fact.values.get("count"):
        return 0
    if outcome.probe in KEY_READINGS:
        return 1
    return 2 if fact is not None and fact.slot == SLOT_CHANGE else 3


# ---------------------------------------------------------------- 摘要

def _cell(value: Any) -> Any:
    if isinstance(value, str) and len(value) > MAX_CELL_CHARS:
        return value[:MAX_CELL_CHARS] + "…"
    return value


def _val(row: Mapping[str, Any], key: str, default: str = "未给") -> str:
    value = row.get(key)
    return default if value is None or str(value).strip() == "" else str(value)


def _listed(rows: Sequence[Mapping[str, Any]], fmt: Callable[[Mapping[str, Any]], str]) -> str:
    shown = "；".join(fmt(r) for r in rows[:MAX_LISTED])
    more = len(rows) - MAX_LISTED
    return shown + ("；另有 %d 条" % more if more > 0 else "")


def _instance_text(rows: Sequence[Mapping[str, Any]]) -> str:
    head = rows[0]
    nodes = [r for r in rows if r.get("node_id")]
    text = "管控平台上的实例 %s（%s）状态 %s，版本 %s" % (
        _val(head, "instance_name"), _val(head, "instance_id"), _val(head, "instance_status"),
        _val(head, "kernel_version", _val(head, "version")))
    if nodes:
        text += "；节点 %d 个：%s" % (len(nodes), _listed(nodes, lambda r: "%s 角色 %s 状态 %s" % (
            _val(r, "node_name"), _val(r, "role"), _val(r, "node_status"))))
    return text


def _components_text(rows: Sequence[Mapping[str, Any]]) -> str:
    counts: Dict[str, int] = {}
    for r in rows:
        key = _val(r, "component_status")
        counts[key] = counts.get(key, 0) + 1
    dist = "，".join("%s×%d" % kv for kv in sorted(counts.items(), key=lambda kv: -kv[1]))
    return "组件 %d 个，状态分布 %s；%s" % (len(rows), dist, _listed(rows, lambda r: "%s(%s,%s) %s" % (
        _val(r, "component_id"), _val(r, "component_type"), _val(r, "role"), _val(r, "component_status"))))


def _ha_text(rows: Sequence[Mapping[str, Any]]) -> str:
    balanced = rows[0].get("balanced")
    return "主备平衡：%s" % {True: "平衡", False: "不平衡"}.get(balanced, "平台没给结论")


def _host_line(r: Mapping[str, Any]) -> str:
    cores = _val(r, "vcpus", "")
    return "%s 状态 %s%s" % (_val(r, "host_name"), _val(r, "status"), "，%s 核" % cores if cores else "")


def _hosts_text(rows: Sequence[Mapping[str, Any]]) -> str:
    related = sum(1 for r in rows if r.get("related"))
    return "主机 %d 台（对上本实例 %d 台）：%s" % (len(rows), related, _listed(rows, _host_line))


def _alarms_text(rows: Sequence[Mapping[str, Any]]) -> str:
    active = sum(1 for r in rows if r.get("active"))
    return "时间窗内本实例告警 %d 条，其中仍激活 %d 条：%s" % (len(rows), active, _listed(
        rows, lambda r: "[%s]%s（首次 %s，最近 %s，%s）" % (_val(r, "severity"), _val(r, "alarm_name"),
                                                       _val(r, "first_alarm_time"), _val(r, "last_alarm_time"),
                                                       "激活" if r.get("active") else _val(r, "status"))))


def _alarm_counts_text(rows: Sequence[Mapping[str, Any]]) -> str:
    parts = ["%s/%s %s 条" % ("系统" if r.get("scope") == "system" else "实例", _val(r, "severity"),
                             _val(r, "count", "?")) for r in rows]
    return "平台当前告警数（全平台口径，不分实例）：" + "，".join(parts)


def _storage_text(rows: Sequence[Mapping[str, Any]]) -> str:
    r = rows[0]
    pct = _val(r, "used_pct", "")
    return "存储已用 %s GB，共 %s GB，%s" % (_val(r, "used_gb"), _val(r, "total_gb"),
                                         "使用率 %s%%" % pct if pct else "使用率平台没给（总量为 0 或缺字段）")


def _inspections_text(rows: Sequence[Mapping[str, Any]]) -> str:
    r = rows[0]
    return "时间窗内平台巡检 %d 次；最近一次 %s「%s」状态 %s，异常项 %s，执行失败项 %s" % (
        len(rows), _val(r, "start_time"), _val(r, "task_name"), _val(r, "status"), _val(r, "abnormal_count", "0"),
        _val(r, "failed_count", "0"))


def _param_history_text(rows: Sequence[Mapping[str, Any]]) -> str:
    return "时间窗内参数模板修改 %d 条：%s" % (len(rows), _listed(rows, lambda r: "%s %s → %s（%s 修改，结果 %s）" % (
        _val(r, "parameter_name"), _val(r, "old_value"), _val(r, "new_value"), _val(r, "updated_at"),
        _val(r, "update_result"))))


def _task_line(r: Mapping[str, Any]) -> str:
    why = "，失败原因 %s" % _cell(_val(r, "fail_reason")) if r.get("fail_reason") else ""
    return "「%s」%s（%s ~ %s%s）" % (_val(r, "name"), _val(r, "status"), _val(r, "created_at"),
                                  _val(r, "ended_at", "未结束"), why)


def _tasks_text(rows: Sequence[Mapping[str, Any]]) -> str:
    return "时间窗内本实例的平台任务 %d 个：%s" % (len(rows), _listed(rows, _task_line))


def operation_line(r: Mapping[str, Any]) -> str:
    """一条操作留痕:什么时间、谁(操作人 user_name)、做了什么、结果 —— 写作要按平台记录写清「谁改的」。"""
    return "%s 操作人 %s 执行「%s」，结果 %s" % (_val(r, "occur_time"), _val(r, "user_name"), _val(r, "trace_name"),
                                          _val(r, "trace_rating"))


def _operations_text(rows: Sequence[Mapping[str, Any]]) -> str:
    return "时间窗内平台上对本实例的操作 %d 条：%s" % (len(rows), _listed(rows, operation_line))


def _backup_line(r: Mapping[str, Any]) -> str:
    secs = r.get("duration_s")
    took = "，用时 %.0f 分钟" % (float(secs) / 60.0) if isinstance(secs, (int, float)) else ""
    why = "，%s" % _cell(_val(r, "detail_message")) if r.get("detail_message") else ""
    return "%s %s（%s ~ %s%s%s）" % (_val(r, "type"), _val(r, "status"), _val(r, "begin_time"),
                                   _val(r, "end_time", "未结束"), took, why)


def _backups_text(rows: Sequence[Mapping[str, Any]]) -> str:
    running = sum(1 for r in rows if not r.get("end_time"))
    return "时间窗内本实例的备份 %d 次%s：%s" % (len(rows), "，其中仍在跑 %d 次" % running if running else "",
                                          _listed(rows, _backup_line))


def _policy_text(rows: Sequence[Mapping[str, Any]]) -> str:
    r = rows[0]
    limit = r.get("rate_limit")
    rate = "不限速" if limit in (0, 0.0) else ("限速 %s MB/s" % _val(r, "rate_limit"))
    return "自动备份策略：全量备份窗口 %s，周期 %s，保留 %s 天，%s，并行 %s，状态 %s" % (
        _val(r, "backup_window"), _val(r, "period"), _val(r, "keep_days"), rate, _val(r, "backup_parallel_degree"),
        _val(r, "status"))


def _restorable_text(rows: Sequence[Mapping[str, Any]]) -> str:
    spans = _listed(rows, lambda r: "%s ~ %s" % (_val(r, "start_time"), _val(r, "end_time")))
    return "可恢复时间段 %d 段（新到旧）：%s" % (len(rows), spans)


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _curve_line(key: Tuple[str, str], points: Sequence[Mapping[str, Any]], unit: str) -> str:
    vals = [(p, _num(p.get("value"))) for p in points]
    vals = [(p, v) for p, v in vals if v is not None]
    if not vals:
        return "%s（%s）%d 个点都没有值" % (key[0], key[1], len(points))
    hi, lo, last = max(vals, key=lambda pv: pv[1]), min(vals, key=lambda pv: pv[1]), vals[-1]

    def num(v: float) -> str:
        return metric_units.attach("%g" % v, unit)
    return "%s（%s）%d 个点，最高 %s（%s），最低 %s（%s），最新 %s（%s）" % (
        key[0], key[1], len(points), num(hi[1]), _val(hi[0], "time"), num(lo[1]), _val(lo[0], "time"), num(last[1]),
        _val(last[0], "time"))


def _series_text(rows: Sequence[Mapping[str, Any]], units: Optional[Mapping[str, str]] = None) -> str:
    """监控曲线:一条曲线(指标 × 节点)一句,给最高、最低、最新与时刻(行数多,逐点列不下);数带单位(metric_units)。"""
    curves: Dict[Tuple[str, str], List[Mapping[str, Any]]] = {}
    for r in rows:
        who = _val(r, "node_role", "") or _val(r, "node_id", "") or _val(r, "dimension", "未归到节点")
        curves.setdefault((_val(r, "metric"), who), []).append(r)
    lines = [_curve_line(k, pts, metric_units.unit_of(k[0], units)) for k, pts in curves.items()]
    more = len(lines) - MAX_LISTED
    return "监控曲线 %d 条：%s%s" % (len(lines), "；".join(lines[:MAX_LISTED]), "；另有 %d 条" % more if more > 0 else "")


def _items_text(rows: Sequence[Mapping[str, Any]]) -> str:
    bad = [r for r in rows if r.get("normal") is not True]
    head = "最近一次平台巡检检查项 %d 项，不正常 %d 项" % (len(rows), len(bad))
    return head + ("：" + _listed(bad, lambda r: "%s（%s）%s" % (_val(r, "item"), _val(r, "status"),
                                                               _cell(_val(r, "result", ""))))
                   if bad else "")


_EMPTY_TEXT = {
    "alarms": "时间窗内本实例没有告警记录",
    "platform_inspections": "时间窗内平台没有对本实例做过巡检",
    "platform_inspection_items": "平台没有可看的巡检检查项",
    "alarm_counts": "平台没有返回告警数",
    "hosts": "平台没有返回主机",
    "components": "平台没有返回组件",
    "param_history": "时间窗内参数模板没有修改记录",
    "backups": "时间窗内本实例没有备份记录",
    "restorable_window": "这段时间没有可恢复时间段",
    "metric_series": "平台在这段时间没有这些指标的数据",
    "backup_policy": "平台没有返回本实例的自动备份策略",
    "tasks": "时间窗内本实例没有平台任务",
    "operations": "时间窗内平台上没有对本实例的操作记录",
}
_TEXT: Dict[str, Callable[[Sequence[Mapping[str, Any]]], str]] = {
    "instance_info": _instance_text, "components": _components_text, "ha_balance": _ha_text,
    "hosts": _hosts_text, "alarms": _alarms_text, "alarm_counts": _alarm_counts_text,
    "storage_usage": _storage_text, "platform_inspections": _inspections_text,
    "platform_inspection_items": _items_text, "param_history": _param_history_text, "tasks": _tasks_text,
    "operations": _operations_text, "backups": _backups_text, "restorable_window": _restorable_text,
    "backup_policy": _policy_text,
}


def _generic_text(rows: Sequence[Mapping[str, Any]]) -> str:
    """没有专门摘要写法的接口:条数 + 前几行的前几个非空字段(数字照抄)。"""
    def one(r: Mapping[str, Any]) -> str:
        pairs = [(k, v) for k, v in r.items() if v not in (None, "", [], {})][:MAX_GENERIC_KEYS]
        return "，".join("%s=%s" % (k, _cell(v)) for k, v in pairs)
    return "取到 %d 条：%s" % (len(rows), _listed(rows, one))


def summary_of(probe: str, rows: Sequence[Mapping[str, Any]], note: str = "",
               units: Optional[Mapping[str, str]] = None) -> str:
    if not rows:
        text = _EMPTY_TEXT.get(probe, "取到了，平台没有返回记录")
    elif probe == "metric_series":
        text = _series_text(rows, units)
    else:
        text = _TEXT.get(probe, _generic_text)(rows)
    return text + ("（%s）" % note if note else "")


# ---------------------------------------------------------------- 结果 → Fact

def _event_at(rows: Sequence[Mapping[str, Any]]) -> str:
    """行里带事件时刻的(告警最近触发、平台巡检开始),取最近的那个当事实时刻;都没有返回空。"""
    times = [str(r.get(k)) for r in rows for k in _EVENT_KEYS if _DB_TIME.match(str(r.get(k) or ""))]
    return max(times) if times else ""


def fact_of(probe: Probe, result: Any, units: Optional[Mapping[str, str]] = None) -> Fact:
    """一个取到了的 MgmtResult → Fact。

    事实时刻只取行里的事件时刻(数据库时钟)。此刻快照(实例、组件、主机、存储水位)和空结果没有事件时刻,留空:
    它们说的是「取数那一刻」或「整个时间窗里没有」,若记成取数时刻,问的是过去时段时会被当成「不在时间窗内」的证据。
    取数时刻放在 values.fetched_at。
    """
    rows = tuple(result.rows or ())
    values = {"api": result.api, "probe": probe.name, "count": len(rows), "fetched_at": str(result.fetched_at or ""),
              "rows": [{k: _cell(v) for k, v in dict(r).items()} for r in rows[:MAX_VALUE_ROWS]]}
    at = "" if probe.name in _SNAPSHOT_PROBES else _event_at(rows)
    summary = summary_of(probe.name, rows, result.note, units) + (
        _recovery_gap(rows, str(result.fetched_at or "")) if probe.name in _GAP_PROBES else "")
    return Fact(source="api:%s" % result.api, summary=summary, slot=probe.slot, at=at, values=values)


def _recovery_gap(rows: Sequence[Mapping[str, Any]], fetched_at: str) -> str:
    """可恢复时间段的「缺口」:最近可恢复到的时刻离取数时刻多久(归档、备份失败时它会一直变大)。"""
    ends = [str(r.get("end_time")) for r in rows if _DB_TIME.match(str(r.get("end_time") or ""))]
    if not ends or not _DB_TIME.match(fetched_at):
        return ""
    fmt = "%Y-%m-%d %H:%M:%S"
    gap = (_dt.datetime.strptime(fetched_at, fmt) - _dt.datetime.strptime(max(ends), fmt)).total_seconds() / 3600.0
    return "；最近可恢复到 %s，离取数时刻 %s 约 %.1f 小时" % (max(ends), fetched_at, max(gap, 0.0))


def _api_table(a: Any) -> Dict[str, str]:
    """探查项 → 登记名(G / T 都有的取首选的那个)。直接引常量,不写常量名的字符串。"""
    return {
        "instance_info": a.G_INSTANCES, "components": a.G_COMPONENTS, "ha_balance": a.G_HA_BALANCE,
        "hosts": a.T_HOSTS, "alarms": a.T_ALARMS, "alarm_counts": a.T_ALARM_COUNTS, "storage_usage": a.G_VOLUME,
        "platform_inspections": a.G_INSPECTIONS, "platform_inspection_items": a.G_INSPECTION_ITEMS,
        "param_history": a.G_PARAM_HISTORY, "tasks": a.G_TASKS, "operations": a.T_OPERATIONS,
        "top_sql": a.T_TOPSQL, "slow_sql_list": a.G_SLOW_LIST, "slow_sql_detail": a.G_SLOW_DETAIL,
        "backups": a.G_BACKUPS, "backup_policy": a.G_BACKUP_POLICY, "restorable_window": a.G_RESTORE,
        "metric_series": a.T_METRICS, "metric_groups": a.T_METRIC_GROUPS, "param_diff": a.G_PARAM_DIFF,
        "dr_status": a.G_DR, "sql_patches": a.G_SQL_PATCH, "plan_bindings": a.G_PLAN_BINDINGS,
    }


def registered_name(probe_name: str) -> str:
    """探查项对应的登记名(没调成时 —— 时间不够、适配层异常、没有管控会话 —— 记「查不了的部分」用);
    认不出的原样返回。"""
    try:
        from ..mgmt import apis
    except ImportError:
        return probe_name
    return _api_table(apis).get(probe_name, probe_name)


def _source_of(api: str) -> str:
    try:
        from ..mgmt import apis
    except ImportError:
        return ""
    return apis.source(api) if api.startswith("api.") else ""


def _not_called(probe: Probe, status: str, note: str) -> Outcome:
    api = registered_name(probe.name)
    return Outcome(probe.name, api, status, _source_of(api), note, called=False)


def _call(fn: Callable[..., Any], probe: Probe, session: Any, start: Optional[str], end: Optional[str],
          kwargs: Optional[Mapping[str, Any]] = None) -> Outcome:
    try:
        result = fn(session, start or None, end or None, **dict(kwargs or {}))
    except Exception as exc:          # noqa: BLE001 —— 适配层承诺不抛;万一抛了也只记这一项没查成
        api = registered_name(probe.name)
        return Outcome(probe.name, api, "platform_error", _source_of(api),
                       note="%s：%s" % (ADAPTER_ERROR, type(exc).__name__))
    if not getattr(result, "ok", False):
        return Outcome(probe.name, result.api, result.status, result.source, result.note)
    units = metric_units.platform_units(session) if probe.name == "metric_series" else None
    try:
        return Outcome(probe.name, result.api, result.status, result.source, fact=fact_of(probe, result, units))
    except FactError as exc:
        return Outcome(probe.name, result.api, "platform_error", result.source, "取到的数换不成事实：%s" % exc)


def _adapters() -> Optional[Any]:
    try:
        from .. import mgmt
    except ImportError:
        return None
    return mgmt


# 本实例没有管控会话(直连模式,或登录档案里没有 dataIp)时,平台侧各项合成一条记进「没查成」,不逐个接口重复同一个原因
NO_SESSION_NAME = "mgmt"
NO_SESSION_LINE = "管控平台接口：本实例没有可用的管控会话（直连模式或登录档案里没有 dataIp），平台侧 %d 项（告警、平台巡检、主机与组件等）本次都没查"


def probe(session: Any, deadline_at: float, probes: Sequence[Probe] = PROBES,
          clock: Callable[[], float] = time.monotonic, start: str = "", end: str = "",
          kwargs: Optional[Mapping[str, Any]] = None) -> ProbeResult:
    """依次探查;deadline_at 是 clock() 口径的截止时刻。start / end 为空时各接口用自己的缺省时间窗
    (告警 24 小时、平台巡检 7 天)。没有 session(管控路径不可用)或时间不够时记成没调(called=False),
    登记名照填,调用方据此写进「查不了的部分」。"""
    mgmt = _adapters()
    outcomes: List[Outcome] = []
    for item in probes:
        fn = getattr(mgmt, item.name, None) if mgmt is not None and session is not None else None
        if fn is None:
            outcomes.append(_not_called(item, "not_enabled", "管控接口不可用"))
        elif deadline_at - clock() < CALL_FLOOR_S:
            outcomes.append(_not_called(item, "timeout", SKIPPED_NOTE))
        else:
            outcomes.append(_call(fn, item, session, start, end, kwargs))
    return ProbeResult(tuple(outcomes))
