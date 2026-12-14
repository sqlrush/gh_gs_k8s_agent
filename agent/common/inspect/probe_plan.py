"""库外探查的补项计划(设计 §3.3):第 1 轮按触发补哪几组、第 1 轮收齐后按首诊与告警核实的结果再补哪几组、
check(第 4 轮)补哪几组。platform_probe 管「怎么调、怎么记」,这里只管「调哪些、用什么时间窗」。

**为什么第 1 轮就要按触发补。** 原有 9 项(实例、组件、主机、告警、水位、平台巡检)回答「平台此刻怎样」,回答不了
「平台上做过什么、跑着什么」—— 变更后巡检要看参数修改历史,主机级告警要看是不是备份、平台任务在跑,日检要看备份与
恢复能力。check 只补缺的槽,而这些槽常被库内实测先填上;模型也不一定跑 check。所以按触发在第 1 轮就带上:

  组            何时补                                                                  补哪几项                      时间窗
  变更类触发    报文 text / source / 告警名写明变更、改参、升级、重启、主备切换等         参数修改历史、任务、操作日志   本次时间窗
  库内参数变化  报文没说,首诊在快照区间内实测到 GUC 参数变化(第 1 轮之后补)               同上                          本次时间窗
  库外负荷      告警指标是主机级(主机 CPU、磁盘 IO、磁盘空间、主机内存)                 备份列表与备份策略、任务、     往回 72 小时
                                                                                         操作日志
  口径不一致    告警核实为 metric_mismatch(第 1 轮之后补;check 里同样补)                 同上                          往回 72 小时
  日检          L0(只给实例),或没有告警而 text / source / ref 写明日检、调度、daily     备份列表、可恢复时间段         各接口缺省

**认法要稳,不误伤普通巡检**:变更只认成词的说法,只出现「参数」两个字不算(「连接数超过参数上限」是现象),变更单号不看,
「上线 / 发布」不算(应用侧变更,平台三项帮不上);主机级只认告警指标表(alert_metrics)认出来的那几类。
**库外负荷往回看 72 小时**:负荷源(备份、平台任务)常在告警之前就开始,改备份窗口、改调度这类改动常在几天前;备份列表的
缺省也是 3 天。早于时间窗的变化槽事实可以当证据(sufficiency.outside_window 的变化槽放宽)。
同一项在一次巡检里只调一次:组与组之间按函数名去重,check 跳过 state.json 里 probed 记下的。

**原有 9 项的时间窗(base_window)**:巡检有时间窗时,平台巡检记录与检查项只取时间窗内的(时间窗外的那次巡检说的是
之前的状态,记进台账会被充分性检查与证据门标成「时间不在窗口内」,check 因此永远「不足」);告警截到时间窗终点、往回用
告警自己的缺省(24 小时,看得到前一天同一时段的同名告警,这条事实的时刻取最近一次触发,仍在窗内);实例、组件、主机、
水位是此刻快照,不用时间窗。巡检没有时间窗(日检)时一律用各接口的缺省。
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import re
from typing import Any, Iterable, List, Optional, Sequence, Set, Tuple

from . import alert_metrics, platform_probe as pp
from .facts import SLOT_CHANGE, SLOT_PHENOMENON, SLOT_SCOPE
from .levels import L0
from .trigger import Trigger

LOAD_LOOKBACK_H = 72.0
DB_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
MISMATCH = "metric_mismatch"

CHANGE_WORDS = re.compile(
    r"变更|改了?参|调了?参|参数(?:调整|修改|变化|变动|下发)|改了?配置|配置(?:调整|修改|变化|变动)"
    r"|升级|扩容|缩容|补丁|重启|主备切换|倒换|switchover|failover",
    re.I,
)
DAILY_WORDS = re.compile(r"日检|每日巡检|每日例行|定时巡检|调度|daily", re.I)
HOST_METRICS = ("host_cpu", "io", "disk")                 # 告警指标表里的主机级几类
_HOST_MEMORY = re.compile(r"主机|服务器|节点|\bos\b|host|sys010", re.I)
_ALERT_KEYS = ("name", "title", "summary")

# 补哪几项:变化槽三项;库外负荷(备份、备份策略、任务、操作日志,都归变化槽:平台上做过 / 正跑着 / 配成了什么 ——
# 库外负荷是备份时,备份窗口被改到业务时段就是根因,策略是关键证据);恢复能力(归现象槽)
LOAD_PROBES: Tuple[pp.Probe, ...] = (pp.Probe("backups", SLOT_CHANGE), pp.Probe("backup_policy", SLOT_CHANGE),
                                     pp.Probe("tasks", SLOT_CHANGE), pp.Probe("operations", SLOT_CHANGE))
RECOVERY_PROBES: Tuple[pp.Probe, ...] = (pp.Probe("backups", SLOT_PHENOMENON),
                                         pp.Probe("restorable_window", SLOT_PHENOMENON))


@dataclasses.dataclass(frozen=True)
class Group:
    reason: str
    probes: Tuple[pp.Probe, ...]
    lookback_h: float = 0.0          # 0:用本次时间窗(没有就用各接口缺省);>0:截止时刻往回这么多小时(不晚于时间窗起点)


CHANGE = Group("变更类触发", pp.CHANGE_PROBES)
GUC_SEEN = Group("首诊在时间窗内看到参数变化", pp.CHANGE_PROBES)
HOST_LOAD = Group("主机级告警，看库外负荷", LOAD_PROBES, LOAD_LOOKBACK_H)
MISMATCH_LOAD = Group("告警口径不一致，看库外负荷", LOAD_PROBES, LOAD_LOOKBACK_H)
DAILY = Group("日检，看备份与恢复能力", RECOVERY_PROBES)
SLOT_GROUPS = {SLOT_CHANGE: Group("缺变化槽", pp.CHANGE_PROBES), SLOT_SCOPE: Group("缺范围槽", pp.SCOPE_PROBES)}


# ---------------------------------------------------------------- 认触发

def _texts(trigger: Trigger) -> Iterable[str]:
    yield trigger.text
    yield trigger.source
    for key in _ALERT_KEYS:
        yield str(trigger.alert.get(key) or "")


def change_asked(trigger: Trigger) -> bool:
    """报文本身说了这是变更后的巡检(或怀疑有变更)。"""
    return any(CHANGE_WORDS.search(text or "") for text in _texts(trigger))


def host_alert(trigger: Trigger) -> bool:
    """告警指标是主机级的(主机 CPU、磁盘 IO、磁盘空间;内存告警写明主机 / 节点时)。"""
    metric = alert_metrics.match(trigger.alert)
    if metric is None:
        return False
    if metric.key in HOST_METRICS:
        return True
    words = " ".join([str(trigger.alert.get("metric") or ""), *(str(trigger.alert.get(k) or "") for k in _ALERT_KEYS)])
    return metric.key == "memory" and bool(_HOST_MEMORY.search(words))


def daily(trigger: Trigger, level: str) -> bool:
    """日检:只给了实例(L0),或没有告警而报文写明日检 / 调度。"""
    if level == L0:
        return True
    return not trigger.alert and any(DAILY_WORDS.search(t or "") for t in (trigger.text, trigger.source, trigger.ref))


def guc_seen(pack: Any) -> bool:
    """首诊在本次时间窗(快照区间)里实测到了 GUC 参数变化。首诊没做成、没取到变更时为 False。"""
    changes = getattr(pack, "changes", None)
    return bool(changes is not None and getattr(changes, "config_diffs", ()))


# ---------------------------------------------------------------- 补哪几组

def before_round(trigger: Trigger, level: str) -> Tuple[Group, ...]:
    """报文就能定的(第 1 轮与原有 9 项一起探,排在前面:时间不够时它们最该先拿到)。"""
    groups: List[Group] = []
    if change_asked(trigger):
        groups.append(CHANGE)
    if host_alert(trigger):
        groups.append(HOST_LOAD)
    if daily(trigger, level):
        groups.append(DAILY)
    return tuple(groups)


def after_round(trigger: Trigger, pack: Any, verdict: str) -> Tuple[Group, ...]:
    """第 1 轮收齐后才知道的:首诊看到参数变化、告警核实为口径不一致。已调过的由 pending 去掉。"""
    groups: List[Group] = []
    if not change_asked(trigger) and guc_seen(pack):
        groups.append(GUC_SEEN)
    if verdict == MISMATCH:
        groups.append(MISMATCH_LOAD)
    return tuple(groups)


def for_check(missing: Sequence[str], second: Sequence[str], verdict: str = "") -> Tuple[Group, ...]:
    """check 要补的:缺的槽与补第二类来源要的槽(变化在前、范围在后),告警口径不一致时再看库外负荷。"""
    wanted = set(missing) | set(second)
    groups = [g for slot, g in SLOT_GROUPS.items() if slot in wanted]
    return tuple(groups + ([MISMATCH_LOAD] if verdict == MISMATCH else []))


def pending(groups: Sequence[Group], done: Iterable[str] = ()) -> Tuple[Tuple[Group, Tuple[pp.Probe, ...]], ...]:
    """各组还要调的项:去掉已调过的,组与组之间按函数名去重(先出现的组为准);一项不剩的组不交出。"""
    seen: Set[str] = set(done)
    out = []
    for group in groups:
        todo = []
        for probe in group.probes:
            if probe.name not in seen:
                seen.add(probe.name)
                todo.append(probe)
        if todo:
            out.append((group, tuple(todo)))
    return tuple(out)


IN_WINDOW = ("platform_inspections", "platform_inspection_items")
UNTIL_END = ("alarms",)


def base_window(name: str, begin: str, end: str) -> Tuple[str, str]:
    """原有 9 项各自的时间窗:平台巡检只取时间窗内,告警截到时间窗终点,其余不用时间窗。"""
    if not begin:
        return "", ""
    if name in IN_WINDOW:
        return begin, end
    return ("", end) if name in UNTIL_END else ("", "")


def _parse(text: str) -> Optional[_dt.datetime]:
    try:
        return _dt.datetime.strptime(str(text or "").strip()[:19], DB_TIME_FORMAT)
    except ValueError:
        return None


def window_of(group: Group, begin: str, end: str, now: str) -> Tuple[str, str]:
    """一组的时间窗(数据库时钟):往回看的组从截止时刻(时间窗终点,没有就是此刻)往回 lookback_h 小时,
    时间窗起点更早时用起点;其余用本次时间窗。算不出时退回本次时间窗。"""
    if group.lookback_h <= 0:
        return begin, end
    stop = _parse(end) or _parse(now)
    if stop is None:
        return begin, end
    start = stop - _dt.timedelta(hours=group.lookback_h)
    given = _parse(begin)
    if given is not None and given < start:
        start = given
    return start.strftime(DB_TIME_FORMAT), end


__all__ = ["base_window", "CHANGE", "DAILY", "GUC_SEEN", "Group", "HOST_LOAD", "LOAD_PROBES", "MISMATCH_LOAD", "RECOVERY_PROBES",
           "after_round", "before_round", "change_asked", "daily", "for_check", "guc_seen", "host_alert", "pending",
           "window_of"]
