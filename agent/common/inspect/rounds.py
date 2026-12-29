"""第 1、2 轮取证(设计 §3.3):三路并行定向 + 时间槽为空时的拐点定位。

第 1 轮几路互不依赖,用守护线程并行、共用一条总截止时间:
  - 库内:首诊「全开」采集(collect_triage,按现象画像开各路;L0 按例行体检);
  - 库内(只有日检):整体体检(health_round,与 record -- gaussdb-health 同一条命令),条目建账时追加进台账;
  - 库外:平台探查(platform_probe);按触发先补几组(变更 / 主机级告警 / 日检,probe_plan.before_round);
  - 触发带告警时:告警核实(verify_alert;只有线索没有告警时没有可核实的对象,不做);
  - 触发原文点名了指标时:取这几项在所问时段的读数(asked;告警已核实的那一项不重复取)。
任何一路失败或超时只让这一路降级,记进「查不了的部分」,其余照常交出。
几路收齐后,首诊在时间窗内看到 GUC 参数变化、或告警核实为口径不一致时,在同一条截止时间内再补(probe_plan.after_round)。
第 2 轮只在时间槽没有任何说法时做拐点定位(库内序列与平台监控曲线互相印证)。
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import re
import time
from typing import Any, Dict, Mapping, Optional, Tuple

from .. import dbclock, io_util
from . import analysis, asked, health_round, load_attribution, moment, platform_probe, probe_plan
from .levels import L0
from .trigger import Trigger

ROUND1_SHARE = 0.40            # 第 1 轮占时限的份额(300 秒时 120 秒),余下留给模型区分性取证与写作
ROUND1_MIN_S = 30.0
ROUND2_SHARE = 0.15
ROUND2_MIN_S = 15.0
TRIAGE_ITEM_TIMEOUT_S = 10.0   # 首诊单项超时,与 diagnose.py triage 的缺省一致
ONSET_LOOKBACK_H = 3           # 没有时间窗时,拐点定位往回看几小时
ROUND1_WORKERS = 5
ASKED_NAME = "点名指标"
INTENT_HEALTH, INTENT_DIAGNOSE = "health", "diagnose"
DB_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


@dataclasses.dataclass(frozen=True)
class Inputs:
    """第 1、2 轮共用的上下文(登录后才齐)。"""
    trigger: Trigger
    level: str
    runner: Any
    instance_key: str
    env_profile: Any
    handle: str
    profile: Any = None        # 现象画像(analysis.build_profile 的结果;没有为 None)
    mgmt: Any = None           # MgmtSession(管控路径不可用为 None)
    begin: str = ""
    end: str = ""
    kb_dir: Any = None
    skills_dir: str = ""       # 技能目录(日检第 1 轮跑体检用;空则不跑)
    child_env: Optional[Mapping[str, str]] = None   # 体检子进程的环境(None 沿用本进程)


@dataclasses.dataclass(frozen=True)
class RoundOne:
    pack: Any = None
    probe: platform_probe.ProbeResult = platform_probe.ProbeResult()
    alert: Optional[analysis.Bridged] = None
    failures: Tuple[str, ...] = ()           # 「首诊：超时」这类一句话
    attribution: Tuple[Any, ...] = ()        # 口径不一致时合成的库外负荷归因记录(load_attribution)
    health: Tuple[Mapping[str, Any], ...] = ()   # 日检体检的台账条目(还没编号,建账时追加)
    asked: asked.Checked = asked.Checked()       # 触发原文点名的指标在所问时段的读数

    @property
    def failed_names(self) -> Tuple[str, ...]:
        return tuple(f.split("：", 1)[0] for f in self.failures)


def query_text(trigger: Trigger) -> str:
    """交给首诊的「原话」:人给的一句话优先;只有告警时用告警各字段拼一句;L0 为空(按例行体检)。"""
    if trigger.text:
        return trigger.text
    alert = trigger.alert
    if not alert:
        return ""
    bits = [str(alert.get(k)) for k in ("name", "metric") if alert.get(k)]
    if alert.get("value"):
        bits.append("当前值 %s" % alert["value"])
    if alert.get("threshold"):
        bits.append("阈值 %s" % alert["threshold"])
    return "告警：" + "，".join(bits) if bits else ""


def db_now(mgmt: Any, instance: str = "") -> str:
    """数据库时钟此刻:有管控会话用它的库钟(登录建档时测好的偏移);没有时按实例档案里的库钟偏移算
    (v1.7.7 P4c,不拿容器本机钟冒充库钟点),档案里也没有偏移才用本机时间。"""
    if mgmt is not None:
        try:
            return str(mgmt.now())
        except Exception:             # noqa: BLE001 —— 取不到库钟就退回本机时间,不影响取证
            pass
    if instance:
        return dbclock.db_now(instance)[0].strftime(DB_TIME_FORMAT)
    return _dt.datetime.now().strftime(DB_TIME_FORMAT)


def _triage(inputs: Inputs, closed: bool = False) -> Any:
    """首诊。只有告警起点的巡检(open_ended),第一次按「此刻」首诊(不给终点:告警多半还在,要看此刻的锁链、
    会话);closed=True 时按告警时段首诊(起止都给,走时段模式),告警已恢复 / 没复现时重跑用。"""
    from ..triage import budget as tbudget, pack as tpack
    end = inputs.end if closed or not open_ended(inputs.trigger) else ""
    kwargs: Dict[str, Any] = dict(
        query_text=query_text(inputs.trigger), intent=INTENT_HEALTH if inputs.level == L0 else INTENT_DIAGNOSE,
        tier=tbudget.TIER_STANDARD, env_profile=inputs.env_profile, instance_key=inputs.instance_key,
        session_handle=inputs.handle, kb_dir=inputs.kb_dir, begin_time=inputs.begin, end_time=end,
        timeout_s=TRIAGE_ITEM_TIMEOUT_S)
    return tpack.collect_triage(inputs.runner, profile=inputs.profile, **kwargs)


def _groups(inputs: Inputs, groups: Tuple[probe_plan.Group, ...], deadline_mono: float,
            done: Tuple[str, ...] = ()) -> platform_probe.ProbeResult:
    """按组探查(各组自己的时间窗),已调过的、前面的组调过的不再调。"""
    out = platform_probe.ProbeResult()
    pending = probe_plan.pending(groups, done)
    now = db_now(inputs.mgmt, inputs.instance_key) if pending else ""
    for group, todo in pending:
        start, end = probe_plan.window_of(group, inputs.begin, inputs.end, now)
        out = out.merged(platform_probe.probe(inputs.mgmt, deadline_mono, todo, start=start, end=end))
    return out


def _probe(inputs: Inputs, deadline_mono: float) -> platform_probe.ProbeResult:
    """按触发补的几组先探(时间不够时它们最该先拿到),原有各项按 probe_plan.base_window 取时间窗。"""
    out = _groups(inputs, probe_plan.before_round(inputs.trigger, inputs.level), deadline_mono)
    called = {o.probe for o in out.outcomes}
    for item in platform_probe.PROBES:
        if item.name not in called:
            start, end = probe_plan.base_window(item.name, inputs.begin, inputs.end)
            out = out.merged(platform_probe.probe(inputs.mgmt, deadline_mono, (item,), start=start, end=end))
    return out


def _verdict_of(one: "RoundOne") -> str:
    alert = one.alert
    return str(getattr(alert.value, "verdict", "") or "") if alert is not None and alert.ok else ""


def _follow_up(inputs: Inputs, one: "RoundOne", deadline_mono: float) -> "RoundOne":
    """三路收齐后才知道要补的(首诊看到参数变化、告警口径不一致)。时间不够也照样记进结果(没调成的进
    「查不了的部分」);没有管控会话时平台侧已合成一条,不再补。"""
    groups = probe_plan.after_round(inputs.trigger, one.pack, _verdict_of(one))
    if inputs.mgmt is None or not groups:
        return one
    extra = _groups(inputs, groups, deadline_mono, tuple(o.probe for o in one.probe.outcomes))
    return dataclasses.replace(one, probe=one.probe.merged(extra)) if extra.outcomes else one


def _alert(inputs: Inputs) -> analysis.Bridged:
    return analysis.verify_alert(inputs.trigger.alert, inputs.runner, inputs.mgmt, db_now(inputs.mgmt, inputs.instance_key))


def needs_verify(trigger: Trigger) -> bool:
    return bool(trigger.alert)


def _asked(inputs: Inputs, metrics: Tuple[Any, ...]) -> asked.Checked:
    return asked.check(metrics, inputs.runner, inputs.mgmt, db_now(inputs.mgmt, inputs.instance_key), inputs.begin,
                       inputs.end)


def _health(inputs: Inputs, budget_s: float) -> Tuple[Mapping[str, Any], ...]:
    return health_round.collect(inputs.skills_dir, inputs.handle, budget_s, env=inputs.child_env)


def needs_health(inputs: Inputs) -> bool:
    return bool(inputs.skills_dir) and health_round.wanted(inputs.trigger, inputs.level)


def round_one(inputs: Inputs, budget_s: float) -> RoundOne:
    deadline = time.monotonic() + max(1.0, budget_s)
    tasks = {"首诊": lambda: _triage(inputs), "平台探查": lambda: _probe(inputs, deadline)}
    if needs_verify(inputs.trigger):
        tasks["告警核实"] = lambda: _alert(inputs)
    metrics = asked.named(inputs.trigger.text, inputs.trigger.alert)
    if metrics:
        tasks[ASKED_NAME] = lambda: _asked(inputs, metrics)
    if needs_health(inputs):
        tasks[health_round.ROUND_NAME] = lambda: _health(inputs, deadline - time.monotonic())
    failures = []

    def on_error(name: str, exc: Exception) -> Any:
        failures.append("%s：%s（%s）" % (name, type(exc).__name__, str(exc)[:120]))
        return None

    def on_timeout(name: str, budget: float) -> Any:
        failures.append("%s：超时（%.0f 秒内没做完）" % (name, budget))
        return None

    results, _timed = io_util.run_daemon_tasks(tasks, max_workers=ROUND1_WORKERS, timeout_s=budget_s,
                                               on_error=on_error, on_timeout=on_timeout)
    alert = results.get("告警核实")
    if alert is not None and not alert.ok:
        failures.append("告警核实：%s" % alert.error)
    checked = results.get(ASKED_NAME) or asked.Checked()
    if checked.missing:
        failures.append("%s：%s没有取到读数" % (ASKED_NAME, "、".join(checked.missing)))
    one = RoundOne(pack=results.get("首诊"), probe=results.get("平台探查") or platform_probe.ProbeResult(),
                   alert=alert, failures=tuple(failures), health=tuple(results.get(health_round.ROUND_NAME) or ()),
                   asked=checked)
    return _settled_triage(inputs, _attribute(_follow_up(inputs, one, deadline)), deadline)


def _attribute(one: RoundOne) -> RoundOne:
    """告警口径不一致、且主机侧的抬升与同时段的备份 / 平台任务对得上时,合成一条归因记录(对不上不记)。"""
    alert = one.alert
    fact = load_attribution.attribute(alert.value, one.probe) if alert is not None and alert.ok else None
    return dataclasses.replace(one, attribution=(fact,)) if fact is not None else one


SETTLED = ("recovered", "not_reproduced")     # 告警此刻已不在:按告警时段重跑首诊
RERUN_MIN_S = 15.0                            # 剩余时间不到这么多就不重跑(首诊单项超时 10 秒,留点余量)
RERUN_NAME = "首诊（告警时段）"


def _settled_triage(inputs: Inputs, one: RoundOne, deadline_mono: float) -> RoundOne:
    """告警已恢复 / 没复现,而第一次首诊是按「此刻」做的:此刻已经正常,看不到告警那段的冲高。按告警时段
    (起点留余量、终点是收到触发的时刻)重跑首诊,做成了就用它;没做成(时间不够、出错)保留第一次的结果,
    并记一笔「没按告警时段重跑」——不静默。告警还在(属实 / 口径不一致)时不重跑:此刻首诊才看得到锁链与会话。"""
    if not (open_ended(inputs.trigger) and inputs.end and _verdict_of(one) in SETTLED):
        return one
    left = deadline_mono - time.monotonic()
    if left < RERUN_MIN_S:
        note = "%s：时间不够（剩 %.0f 秒），没按告警时段重跑，首诊只有此刻的结果" % (RERUN_NAME, max(left, 0.0))
        return dataclasses.replace(one, failures=one.failures + (note,))
    errors: list = []
    results, _timed = io_util.run_daemon_tasks(
        {RERUN_NAME: lambda: _triage(inputs, closed=True)}, max_workers=1, timeout_s=left,
        on_error=lambda k, exc: errors.append("%s：%s（%s）" % (k, type(exc).__name__, str(exc)[:120])),
        on_timeout=lambda k, b: errors.append("%s：超时（%.0f 秒内没做完）" % (k, b)))
    pack = results.get(RERUN_NAME)
    if pack is None:
        kept = tuple("%s；首诊保留此刻的结果" % e for e in errors) or ("%s：没有结果；首诊保留此刻的结果" % RERUN_NAME,)
        return dataclasses.replace(one, failures=one.failures + kept)
    return dataclasses.replace(one, pack=pack)


def onset_window(inputs: Inputs, now_text: str) -> Tuple[str, str]:
    """拐点定位的窗口:有时间窗用它,否则此刻往回 ONSET_LOOKBACK_H 小时。"""
    if inputs.begin:
        return inputs.begin, inputs.end or now_text
    try:
        end = _dt.datetime.strptime(now_text, DB_TIME_FORMAT)
    except ValueError:
        end = _dt.datetime.now()
    return (end - _dt.timedelta(hours=ONSET_LOOKBACK_H)).strftime(DB_TIME_FORMAT), end.strftime(DB_TIME_FORMAT)


def round_two(inputs: Inputs, budget_s: float) -> analysis.Bridged:
    start, end = onset_window(inputs, db_now(inputs.mgmt, inputs.instance_key))
    results, _timed = io_util.run_daemon_tasks(
        {"拐点定位": lambda: analysis.detect_onset(inputs.runner, inputs.mgmt, start, end,
                                                analysis.focus_of(inputs.profile, inputs.trigger.alert))},
        max_workers=1, timeout_s=budget_s,
        on_error=lambda k, exc: analysis.Bridged(analysis.ONSET, error="%s：%s" % (type(exc).__name__, exc)),
        on_timeout=lambda k, b: analysis.Bridged(analysis.ONSET, error="超时（%.0f 秒内没做完）" % b))
    return results.get("拐点定位") or analysis.Bridged(analysis.ONSET, error="没有结果")


def budgets(limit_s: float, used_s: float) -> Tuple[float, float]:
    """第 1、2 轮各自的预算:按时限份额,且不超过取证截止线前的剩余时间。"""
    from ..triage.budget import INSPECT_EVIDENCE_SHARE
    left = max(0.0, limit_s * INSPECT_EVIDENCE_SHARE - used_s)
    one = min(max(ROUND1_MIN_S, limit_s * ROUND1_SHARE), left)
    two = min(max(ROUND2_MIN_S, limit_s * ROUND2_SHARE), max(0.0, left - one))
    return one, two


# 调度方报文里的绝对时刻:日期、钟点,可带小数秒与时区(Z / ±HH:MM / ±HHMM);ISO 的 T 也认
_ABS_TIME = re.compile(r"^\s*(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:[.,]\d{1,9})?\s*"
                       r"(Z|z|[+-]\d{2}:?\d{2})?\s*$")


def db_clock_text(value: str, db_timezone: str) -> str:
    """报文里的绝对时刻 → 数据库所在时区的 'YYYY-MM-DD HH:MM:SS'(中间件的时间参数只收这种写法,带时区后缀
    会被整条拒掉)。带时区的按偏移换算到库时区;不带时区的本来就是数据库时钟,只规整写法;认不出的原样返回
    (相对写法交给 absolute_times,写错的由技能报出)。"""
    m = _ABS_TIME.match(str(value or ""))
    if not m:
        return value
    naive = _dt.datetime.strptime("%s %s" % (m.group(1), m.group(2)), DB_TIME_FORMAT)
    zone = m.group(3)
    if not zone:
        return naive.strftime(DB_TIME_FORMAT)
    from .. import timeline as tl
    aware = naive.replace(tzinfo=tl.resolve_tz("UTC" if zone.upper() == "Z" else zone))
    return aware.astimezone(tl.resolve_tz(db_timezone)).strftime(DB_TIME_FORMAT)


ALERT_LEAD = _dt.timedelta(minutes=15)     # 告警起点往前留的余量:告警要连续几个采集周期越线才报(平台周期多为 1–5 分钟)


def open_ended(trigger: Trigger) -> bool:
    """巡检的时间窗只有告警起点(报文没给 window):首诊截到收到触发的此刻,巡检自己的时间窗仍是「起点 ~ 此刻」,
    台账标记不写终点 —— 巡检进行中补采到的库外实测(仍激活的告警最近一次触发)晚于收到触发的时刻也算窗内。"""
    return not (trigger.window.get("from") or trigger.window.get("to")) and bool(trigger.alert.get("starts_at"))


def _alert_span(begin: str, end: str) -> Tuple[str, str]:
    """告警窗口:起点往前留 ALERT_LEAD;终点是收到触发的此刻。起点认不出就原样交出、不给终点(由技能报错);
    钟差让起点晚于此刻时不给终点(只有起点,与改前一样)。"""
    try:
        start = _dt.datetime.strptime(begin, DB_TIME_FORMAT) - ALERT_LEAD
    except ValueError:
        return begin, ""
    try:
        stop = _dt.datetime.strptime(end, DB_TIME_FORMAT)
    except ValueError:
        stop = None
    span_end = end if stop is not None and start < stop else ""
    return start.strftime(DB_TIME_FORMAT), span_end


def _text_window(text: str, db_timezone: str, now: Optional[_dt.datetime]) -> Tuple[str, str]:
    """原话里的时段:先按首诊的换算(「昨天 08:00 到 09:20」「N 分钟前」),认不出再认时点(moment)。
    首诊把「昨天两点」换算成昨天整天的,写了钟点就按钟点。"""
    from ..triage.assessment import relative_window
    from ..triage.reltime import local_now, squeezed, yesterday_window
    text = squeezed(text)
    here = local_now(db_timezone, now)
    found, point = relative_window(text, db_timezone, now), moment.window_in(text, here)
    whole_day = found == yesterday_window(text, here)
    return point if point[0] and (whole_day or not any(found)) else found


def window_of(trigger: Trigger, db_timezone: str, now: Optional[_dt.datetime] = None) -> Tuple[str, str]:
    """触发里的时间窗 → 首诊的 begin/end(数据库所在时区)。优先 window,其次告警起点,再从原话里换算;都没有为空。
    带时区的绝对时刻先换成库时区的钟点(db_clock_text)。

    只有告警起点时:起点往前留 ALERT_LEAD,终点取收到触发的此刻(库钟)。首诊要起止都有才走时段模式(快照对、
    计划变化、时段实测);只给起点时它既不做时段分析、也不做此刻的会话采样(有起点就不采),告警巡检两头落空 ——
    尤其已恢复的告警,冲高常在告警之前就开始了。"""
    from ..triage.reltime import absolute_times
    alert_only = open_ended(trigger)
    begin, end = trigger.window.get("from", ""), trigger.window.get("to", "")
    if alert_only:
        begin = str(trigger.alert.get("starts_at") or "")
    begin, end = db_clock_text(begin, db_timezone), db_clock_text(end, db_timezone)
    try:
        if alert_only:
            return _alert_span(*absolute_times(begin, "now", db_timezone, now))
        if begin or end:
            return absolute_times(begin, end, db_timezone, now)
        return _text_window(trigger.text, db_timezone, now) if trigger.text else ("", "")
    except ValueError:
        return "", ""
