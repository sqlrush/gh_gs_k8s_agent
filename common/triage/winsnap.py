"""首诊只给了时间段、没给快照号时,换成包住所问时段的最小 WDR 快照对,让现有的 WDR 任务照常跑。

原先 diagnose.py triage 只给 --begin-time/--end-time 时,首诊不换算快照对:instance_time、等待事件、负载序列、
语句对比一个都不跑,时间模型的数据库总耗时必是空,只能判「未取得覆盖所问故障时段的快照或语句记录」。

这里只做选择与说明,不取数、不相减(快照号交回首诊,由它原有的 WDR 任务去取):
  · 当前对:timewin.cover 选包住所问时段的最小快照对,两端都必须是快照(终点晚于最新快照时没有快照对,如实说);
  · 基线对:紧挨在当前对之前、快照个数相同的一对(语句对比用),不能跨过实例重启;
  · 同期对:前一天同时段的一对(recurring.prior_pair,v1.7.0)。基线对不是同期,每天定时跑的语句在基线对里
    常常一次没跑,会被判成新增;判成新增的再拿同期对核对一次(recurring.observe);
  · 快照对比所问时段宽很多(整点快照套 10 分钟,超过 timewin.DILUTE_FACTOR 倍)时,按快照对算的数据库耗时速率会被
    摊薄,不交给时间模型去判「负载正常」(window_seconds 给 0);分钟级走势由 winprobe 的活跃会话补;
  · 拐点:整点快照的负载序列不足 3 点时判不出拐点,用 winprobe 取到的分钟级活跃会话(之前同长一段 + 所问时段)补;
  · 只到分钟的 --begin-time/--end-time 补成带秒(diag.sql_plan_drift 等脚本的时间参数必须带秒,否则中间件拒绝)。
取数失败(快照目录、库时钟读不到)一律当作没有快照对,首诊照旧走只给时间的老路,不让首诊失败。
时间一律按数据库所在时区(快照时间就是这么存的)。
"""
from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, replace
from typing import Optional, Tuple

from .. import timewin, windata
from . import recurring, time_model, winprobe

SOURCE = "triage.window_snapshots"
METRIC = "window_snapshot_span_s"
MIN_ONSET_POINTS = 3          # time_model.detect_onset_shape 至少要 3 个点
_TS = "%Y-%m-%d %H:%M:%S"


@dataclass(frozen=True)
class SnapPlan:
    """所问时段 → 快照对。begin_snap/end_snap 为 None 表示没有可用的快照对(note 说明原因)。"""
    want_from: _dt.datetime
    want_to: _dt.datetime
    note: str
    begin_snap: Optional[int] = None
    end_snap: Optional[int] = None
    base_begin_snap: Optional[int] = None
    base_end_snap: Optional[int] = None
    span_s: float = 0.0
    prior_begin_snap: Optional[int] = None     # 前一天同时段的一对(recurring.prior_pair);没有为 None
    prior_end_snap: Optional[int] = None

    @property
    def prior(self) -> Optional[Tuple[int, int]]:
        if self.prior_begin_snap is None or self.prior_end_snap is None:
            return None
        return self.prior_begin_snap, self.prior_end_snap

    @property
    def has_pair(self) -> bool:
        return self.begin_snap is not None and self.end_snap is not None

    @property
    def coarse(self) -> bool:
        """快照对比所问时段宽很多,或者根本没有快照对:要靠分钟级的活跃会话补分辨率。"""
        want_s = max(1.0, (self.want_to - self.want_from).total_seconds())
        return not self.has_pair or self.span_s > timewin.DILUTE_FACTOR * want_s

    @property
    def window_seconds(self) -> float:
        """交给时间模型算速率的窗口长度;宽窗口给 0,不拿摊薄后的速率判「负载正常」。"""
        return self.span_s if self.has_pair and not self.coarse else 0.0


def facts(plan: Optional[SnapPlan]) -> Tuple[winprobe.Fact, ...]:
    """有快照对时记一条时段实测:实际评估的是哪一段、为什么、宽了多少(编号由首诊统一分配)。

    没有快照对时不记 —— 时段覆盖由首诊原有的历史来源核对交代,也不能让「已取得时段实测」的缺证判定误以为有数。"""
    if plan is None or not plan.has_pair:
        return ()
    return (winprobe.Fact(SOURCE, plan.note, METRIC, plan.span_s, (plan.want_to - plan.want_from).total_seconds(),
                          ("快照 %d" % plan.begin_snap, "快照 %d" % plan.end_snap), category="time_model"),)


def full_time(text: str) -> str:
    """只到分钟的时间补成带秒(diag.sql_plan_drift 等脚本的 DateTime 参数必须 yyyy-MM-dd HH:mm:ss);看不懂的原样返回。"""
    raw = str(text or "").strip()
    if not raw:
        return text
    try:
        return timewin.parse_time(raw, "时间").strftime(_TS)
    except ValueError:
        return text


def refine_onset(model: time_model.TimeModelSummary, facts) -> time_model.TimeModelSummary:
    """WDR 序列判不出拐点(整点快照套一小段时间,序列不足 3 点)时,用所问时段的分钟级活跃会话补上。

    只补拐点形状、时刻、峰值 / 基线比和出处(onset_source = 那条活跃会话证据的来源,时间线据此引用它的编号、
    写明「按 ASP 每分钟活跃会话判出,分辨率一分钟」),其余字段不动;返回新对象,不改原对象。"""
    if model.onset_shape != "unknown":
        return model
    fact = next((f for f in facts if len(getattr(f, "minutes", ())) >= MIN_ONSET_POINTS), None)
    if fact is None:
        return model
    # 渐变拐点改报开始升高的那一分钟(分钟桶按起点记时),规则与巡检拐点定位共用(time_model.bucket_onset)
    shape, ts, ratio = time_model.bucket_onset(fact.minutes)
    if shape == "unknown":
        return model
    return replace(model, onset_shape=shape, onset_ts=ts, peak_to_baseline_ratio=ratio, onset_source=fact.source)


def _parse(begin_time: str, end_time: str):
    try:
        begin, end = (timewin.parse_time(str(v or "")[:19], "时间") for v in (begin_time, end_time))
    except ValueError:
        return None
    return (begin, end) if begin < end else None


def resolve(runner, begin_time: str, end_time: str) -> Optional[SnapPlan]:
    """时段写法看不懂返回 None(首诊照旧);其余情况总返回 SnapPlan,读库失败当作没有快照。"""
    want = _parse(begin_time, end_time)
    if want is None:
        return None
    try:
        clock = windata.clock(runner, with_stats_reset=False)
        points = sorted(windata.snapshot_points(runner), key=lambda p: p.at)
    except Exception:   # noqa: BLE001 —— 快照对只是增强,中间件任何异常都不能拖垮首诊
        clock, points = None, []
    now = clock.db_now if clock else max([p.at for p in points] + [want[1]])
    reset = clock.reset_at if clock else None
    started = clock.postmaster_start if clock else None
    # 端点容忍与 Top SQL 时段榜同一套(timewin.endpoint_slack):终点只比快照晚几秒时不再往后多取一个快照、评估成两倍长
    cov = timewin.cover(want[0], want[1], points, now, reset_at=reset, started_at=started,
                        slack=timewin.endpoint_slack(want[0], want[1]))
    if not (cov.start and cov.end and cov.start.kind == cov.end.kind == "snapshot"):
        return SnapPlan(want[0], want[1], _no_pair_note(cov, points))
    base = _base_pair(points, cov.start, cov.end, reset)
    prior = recurring.prior_pair(points, cov.start, cov.end, reset)
    return SnapPlan(want[0], want[1], _pair_note(cov, base, prior), begin_snap=int(cov.start.ref),
                    end_snap=int(cov.end.ref), base_begin_snap=int(base[0].ref) if base else None,
                    base_end_snap=int(base[1].ref) if base else None, span_s=cov.span_s,
                    prior_begin_snap=int(prior[0].ref) if prior else None,
                    prior_end_snap=int(prior[1].ref) if prior else None)


def _base_pair(points, start, end, reset):
    """紧挨在当前对之前、快照个数相同的一对;跨过实例重启或不够早就没有。"""
    i, j = points.index(start), points.index(end)
    k = i - (j - i)
    if k < 0 or (reset is not None and points[k].at < reset):
        return None
    return points[k], start


def _pair_note(cov: timewin.Coverage, base, prior=None) -> str:
    text = "首诊的快照区间：" + cov.note
    if base:
        text += "语句对比的基线取紧挨在前的 %s → %s。" % (base[0].label(), base[1].label())
    if base and prior:
        text += "判成新增的语句另与前一天同时段 %s → %s 核对。" % (prior[0].label(), prior[1].label())
    return text


def _no_pair_note(cov: timewin.Coverage, points) -> str:
    span = "%s–%s" % (cov.want_from.strftime("%m-%d %H:%M"), cov.want_to.strftime("%H:%M"))
    if cov.start is not None and cov.end is not None and cov.end.kind == "live":
        latest = points[-1].label() if points else cov.start.label()
        why = "所问时段 %s 结束时还没有更新的 WDR 快照（最近一个是 %s），这段时间没有快照对" % (span, latest)
    else:
        why = cov.note.rstrip("。")
    return why + "：等待事件和语句的快照对比做不了，所问时段的分钟级走势只能看落表的活跃会话采样。"
