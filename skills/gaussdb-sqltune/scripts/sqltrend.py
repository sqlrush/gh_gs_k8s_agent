"""SQL 优化第 ① 段「现状与趋势」:取数、相减、判定都在这里,模型只转述(2026-10-26 回答模板化 R4)。

三条只读白名单脚本(走中间件要先登记;交付闸按脚本名全串检索,故写全):
  sqltune.stat_now      dbe_perf.statement:自统计清零以来的执行次数与平均 / 最大 / 最小耗时(实测)
  sqltune.stat_trend    WDR 快照里这条语句的累计值:相邻快照相减 → 按小时的次数与平均耗时
  sqltune.exec_history  statement_history 按小时:记下的执行里最慢多少、执行计划指纹(计划只在变化时给出)

**拐点与计划变化由脚本判定,不让模型拿数去推。** 某小时平均耗时 ≥ 此前 24 小时中位数的 JUMP_RATIO 倍、
且绝对值 ≥ JUMP_MIN_MS,算「突然变慢」(取最早的一次)。从某小时起连续 SHIFT_HOURS 个点都 ≥ 起点前 24 小时
中位数的 JUMP_RATIO 倍,算「持续变慢」(不设 100 ms 下限:几 ms 抬到几十 ms 并一直维持,单看哪一小时都不够
「突然变慢」,却是实打实的变慢,起点就是查原因的锚点)。计划指纹只是粗筛(绑定值不同也会让指纹不同),
再按计划的节点结构核对一遍,结构真的变了才算「计划变了」。
任何一条脚本取不到(白名单未登记、视图没权限、保留期外)都只落到这一节的说明里,不影响调优主流程。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import datetime as _dt
import re
import statistics
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

STAT_SCRIPT = "sqltune.stat_now"
TREND_SCRIPT = "sqltune.stat_trend"
HISTORY_SCRIPT = "sqltune.exec_history"
TREND_DAYS = 7
JUMP_RATIO = 3.0
JUMP_MIN_MS = 100.0
BASELINE_HOURS = 24
MIN_BASELINE_POINTS = 3
CORRELATE_HOURS = 2           # 突然变慢与计划变化相隔不超过这么多小时,就说两者吻合
SHIFT_HOURS = 3               # 持续变慢:起点起至少连续这么多个有执行的小时都 ≥ 起点前基线的 JUMP_RATIO 倍
SHIFT_MIN_MS = 10.0           # 持续变慢那段的平均耗时不到这个数不报(亚毫秒、几毫秒间的倍数抖动没有诊断意义)
PLAN_MAX = 2500
HOUR_FMT = "%Y-%m-%d %H:00"


@dataclass(frozen=True)
class Stats:
    calls: int
    avg_ms: float
    max_ms: float
    min_ms: float
    total_ms: float
    cpu_ms: float
    io_ms: float


@dataclass(frozen=True)
class HourPoint:
    hour: str            # YYYY-MM-DD HH:00(这一段结束快照所在的那一小时)
    calls: int
    total_ms: float
    since: str = ""      # 这一点覆盖的时段:最早的起始快照时刻(YYYY-MM-DD HH:MM);快照在整点后几秒时 since 是上一小时
    until: str = ""      # 最晚的结束快照时刻

    @property
    def avg_ms(self) -> float:
        return self.total_ms / self.calls if self.calls else 0.0


@dataclass(frozen=True)
class Jump:
    hour: str
    avg_ms: float
    baseline_ms: float

    @property
    def ratio(self) -> float:
        return self.avg_ms / self.baseline_ms if self.baseline_ms else 0.0


@dataclass(frozen=True)
class Shift:
    """持续变慢:从 hour 起到 last_hour,连续 hours 个有执行的小时都 ≥ 起点前 24 小时中位数的 JUMP_RATIO 倍。"""
    hour: str
    last_hour: str
    hours: int
    avg_ms: float          # 这几个小时按执行次数加权的平均耗时
    baseline_ms: float
    ongoing: bool          # 一直持续到最后一个点,还没回落

    @property
    def ratio(self) -> float:
        return self.avg_ms / self.baseline_ms if self.baseline_ms else 0.0


@dataclass(frozen=True)
class HistHour:
    hour: str
    runs: int
    avg_ms: float
    max_ms: float
    plan_sig: str
    plan: str


@dataclass(frozen=True)
class PlanChange:
    hour: str
    before_hour: str
    before_plan: str
    after_plan: str


@dataclass(frozen=True)
class TrendReport:
    stats: Optional[Stats] = None
    stats_note: str = ""
    points: Tuple[HourPoint, ...] = ()
    resets: Tuple[str, ...] = ()
    jump: Optional[Jump] = None
    trend_note: str = ""
    history: Tuple[HistHour, ...] = ()
    changes: Tuple[PlanChange, ...] = ()
    plan_note: str = ""
    shift: Optional[Shift] = None
    lost: tuple = ()               # lostindex.LostIndex:历史计划用过、现在索引目录里没有的索引
    lost_note: str = ""
    inflight: object = None        # sqlinflight.Inflight:此刻还没结束的那一次(sqltune 找到正在执行的会话时才有)


# ---------------------------------------------------------------- 纯函数

def _num(row: dict, key: str) -> float:
    try:
        return float(str(row.get(key) or "").strip() or 0)
    except ValueError:
        return 0.0


def parse_stats(rows: Sequence[dict]) -> Optional[Stats]:
    """没有这条语句(统计清零后没再跑过)返回 None。"""
    if not rows or not int(_num(rows[0], "calls")):
        return None
    r = rows[0]
    return Stats(int(_num(r, "calls")), _num(r, "avg_ms"), _num(r, "max_ms"), _num(r, "min_ms"),
                 _num(r, "total_ms"), _num(r, "cpu_ms"), _num(r, "io_ms"))


def _hour_of(ts: str) -> str:
    return _dt.datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S").strftime(HOUR_FMT)


def hourly(rows: Sequence[dict]) -> Tuple[Tuple[HourPoint, ...], Tuple[str, ...]]:
    """快照累计值 → 按小时的增量。后一个比前一个小 = 计数器清零过,那一段丢弃并记下时刻。"""
    rows = sorted(rows, key=lambda r: int(_num(r, "snapshot_id")))
    acc: Dict[str, List[float]] = {}
    spans: Dict[str, List[str]] = {}
    resets: List[str] = []
    for prev, cur in zip(rows, rows[1:]):
        d_calls = _num(cur, "calls") - _num(prev, "calls")
        d_us = _num(cur, "total_us") - _num(prev, "total_us")
        if d_calls < 0 or d_us < 0:
            resets.append(str(cur.get("snap_ts") or "")[:16])
            continue
        if d_calls == 0:
            continue
        hour = _hour_of(str(cur.get("snap_ts")))
        slot = acc.setdefault(hour, [0.0, 0.0])
        slot[0] += d_calls
        slot[1] += d_us / 1000.0
        span = spans.setdefault(hour, [str(prev.get("snap_ts") or "")[:16], ""])
        span[1] = str(cur.get("snap_ts") or "")[:16]
    points = tuple(HourPoint(h, int(c), t, spans[h][0], spans[h][1]) for h, (c, t) in sorted(acc.items()))
    return points, tuple(resets)


def _with_baseline(points: Sequence[HourPoint]) -> List[Tuple[HourPoint, List[float]]]:
    """每个小时配上它此前 BASELINE_HOURS 小时内各点的平均耗时(判突然变慢的基线)。"""
    stamps = [_dt.datetime.strptime(p.hour, HOUR_FMT) for p in points]
    out = []
    for i, p in enumerate(points):
        lo = stamps[i] - _dt.timedelta(hours=BASELINE_HOURS)
        out.append((p, [q.avg_ms for q, t in zip(points[:i], stamps[:i]) if t >= lo]))
    return out


def find_jump(points: Sequence[HourPoint]) -> Optional[Jump]:
    """最早一个「平均耗时 ≥ 此前 24 小时中位数 JUMP_RATIO 倍、且 ≥ JUMP_MIN_MS」的小时。"""
    for p, base in _with_baseline(points):
        if len(base) < MIN_BASELINE_POINTS:
            continue
        median = statistics.median(base)
        if median > 0 and p.avg_ms >= JUMP_RATIO * median and p.avg_ms >= JUMP_MIN_MS:
            return Jump(p.hour, p.avg_ms, median)
    return None


def _run_above(points: Sequence[HourPoint], threshold: float) -> List[HourPoint]:
    """从第一个点起,连续 ≥ threshold 的那一段(第一个点就不够 = 空)。"""
    out: List[HourPoint] = []
    for p in points:
        if p.avg_ms < threshold:
            break
        out.append(p)
    return out


def _weighted_avg(points: Sequence[HourPoint]) -> float:
    calls = sum(p.calls for p in points)
    return sum(p.total_ms for p in points) / calls if calls else 0.0


def _not_daily_rhythm(by_hour: Dict[str, HourPoint], first: HourPoint, ongoing: bool) -> bool:
    """排除每天都有的白天抬升:昨天同一小时有点,就要求起点也 ≥ 它的 JUMP_RATIO 倍;
    昨天同一小时没有点(窗口第一天)比不了,只认一直持续到最后、还没回落的。"""
    prev = (_dt.datetime.strptime(first.hour, HOUR_FMT) - _dt.timedelta(hours=24)).strftime(HOUR_FMT)
    same = by_hour.get(prev)
    if same is None:
        return ongoing
    return first.avg_ms >= JUMP_RATIO * same.avg_ms


def find_shift(points: Sequence[HourPoint]) -> Optional[Shift]:
    """最早一个持续变慢的起点:从这一小时起连续 ≥ SHIFT_HOURS 个点都 ≥ 起点前 24 小时中位数的 JUMP_RATIO 倍,
    这段平均 ≥ SHIFT_MIN_MS,且不是每天同一时段都有的抬升。基线固定取起点之前的,不随变慢后的点滚动
    (滚动基线几小时后就把变慢吸收掉了)。"""
    by_hour = {p.hour: p for p in points}
    for i, (p, base) in enumerate(_with_baseline(points)):
        if len(base) < MIN_BASELINE_POINTS:
            continue
        median = statistics.median(base)
        run = _run_above(points[i:], JUMP_RATIO * median) if median > 0 else []
        if len(run) < SHIFT_HOURS or _weighted_avg(run) < SHIFT_MIN_MS:
            continue
        ongoing = i + len(run) == len(points)
        if _not_daily_rhythm(by_hour, run[0], ongoing):
            return Shift(run[0].hour, run[-1].hour, len(run), _weighted_avg(run), median, ongoing)
    return None


def onset_hour(r: "TrendReport") -> Optional[str]:
    """变慢起点:突然变慢的那一小时与持续变慢的起点里较早的一个;都没有 = None。"""
    hours = [x.hour for x in (r.jump, r.shift) if x is not None]
    return min(hours) if hours else None


def onset_point(r: "TrendReport") -> Optional[HourPoint]:
    start = onset_hour(r)
    return next((p for p in r.points if p.hour == start), None) if start else None


def onset_span(r: "TrendReport", hour: str) -> str:
    """「变慢从哪开始」的写法:有快照时刻时只写快照区间。小时标按结束快照取整,快照不在整点(比如第 06 分)时
    「从 21:00 那一小时起」实际是 20:06 之后就变慢了,照抄小时标会把起点说晚将近一小时(1.6.2)。没记快照时刻时退回小时标。"""
    p = next((q for q in r.points if q.hour == hour), None)
    if p is not None and p.since and p.until:
        return "快照 %s 到快照 %s 之间" % (p.since, p.until)
    return "%s 这一小时" % hour


def end_text(r: "TrendReport", hour: str) -> str:
    """某一点的结束时刻:有快照时刻时写「快照 B」,没有时退回小时标。"""
    p = next((q for q in r.points if q.hour == hour), None)
    return "快照 %s" % p.until if p is not None and p.until else hour


def onset_floor(r: "TrendReport") -> Optional[str]:
    """变慢最早可能从哪个整点开始:起点那一段的起始快照所在小时(快照在整点后几秒时比小时标早一小时)。
    拿执行历史(按执行时刻取整点)比「变慢前后」时用它,免得把变慢那一段里的执行当成变慢之前。"""
    p = onset_point(r)
    if p is None:
        return onset_hour(r)
    if not p.since:
        return (_dt.datetime.strptime(p.hour, HOUR_FMT) - _dt.timedelta(hours=1)).strftime(HOUR_FMT)
    return min(p.hour, _dt.datetime.strptime(p.since, "%Y-%m-%d %H:%M").strftime(HOUR_FMT))


def judged_any(points: Sequence[HourPoint]) -> bool:
    """有没有哪个小时的基线够数(此前 24 小时至少 MIN_BASELINE_POINTS 个点)。一个都没有 = 执行太稀或刚开始执行,判不了突然变慢
    (如一天只跑一次的批量语句),不能说「没有突然变慢」。"""
    return any(len(base) >= MIN_BASELINE_POINTS for _p, base in _with_baseline(points))


def unjudged_hours(points: Sequence[HourPoint]) -> Tuple[str, ...]:
    """能判的小时出现以后,又因此前 24 小时点数不够而判不了的那些小时(窗口开头还没攒够基线的不算)。"""
    out: List[str] = []
    seen = False
    for p, base in _with_baseline(points):
        enough = len(base) >= MIN_BASELINE_POINTS
        seen = seen or enough
        if seen and not enough:
            out.append(p.hour)
    return tuple(out)


def plan_shape(plan: str) -> Tuple[str, ...]:
    """计划的节点结构:只留首行与 `->` 节点行,去掉括号里的估算 / 实际值与全部数字。绑定值不同不改变它。"""
    out = []
    for i, line in enumerate((plan or "").splitlines()):
        if not line.strip() or (i > 0 and "->" not in line):
            continue
        text = line
        while True:
            stripped = re.sub(r"\([^()]*\)", "", text)
            if stripped == text:
                break
            text = stripped
        out.append(" ".join(re.sub(r"\d+", "", text).split()))
    return tuple(out)


def parse_history(rows: Sequence[dict]) -> Tuple[HistHour, ...]:
    return tuple(HistHour(str(r.get("hour") or "")[:13] + ":00", int(_num(r, "runs")), _num(r, "avg_ms"),
                          _num(r, "max_ms"), str(r.get("plan_sig") or ""), str(r.get("query_plan") or ""))
                 for r in sorted(rows, key=lambda r: str(r.get("hour") or "")))


def plan_changes(hist: Sequence[HistHour]) -> Tuple[PlanChange, ...]:
    out: List[PlanChange] = []
    prev: Optional[HistHour] = None
    for h in hist:
        if not h.plan_sig:
            continue
        if prev is not None and h.plan_sig != prev.plan_sig and h.plan:
            if plan_shape(h.plan) != plan_shape(prev.plan):
                out.append(PlanChange(h.hour, prev.hour, prev.plan, h.plan))
        if h.plan:                                     # 指纹变了才带计划;没带的沿用上一份
            prev = h
        elif prev is None:
            prev = h
    return tuple(out)


def no_record_before_jump(r: "TrendReport") -> bool:
    """变慢了(突然或持续),可变慢之前一次执行都没记下(单次没到记录门槛,或早于执行历史的保留期):
    记下的计划全是变慢之后的,比不了变慢前后的计划,不能据此说「计划没变」。"""
    start = onset_floor(r)
    return start is not None and bool(r.history) and all(h.hour >= start for h in r.history)


# ---------------------------------------------------------------- 取数

def _try(runner, script: str, values: dict):
    """取不到(未登记、执行报错、中间件拒绝)→ (None, 原因)。参数错、列定义错这类缺陷照常抛出,不在这里吞掉。"""
    from common.grmp.errors import QueryError
    from common.grmp.registry import RegistryError
    try:
        return runner.run(script, values), ""
    except (QueryError, RegistryError) as exc:
        first = (str(exc).splitlines() or [type(exc).__name__])[0]
        return None, first[:200]


NO_ID_NOTE = "没有 sql_id(按 SQL 文本调优),现状与趋势暂不可得;用 sql_id 调优才有。"


def unavailable(note: str = NO_ID_NOTE) -> TrendReport:
    return TrendReport(stats_note=note)


def collect(runner, sql_id: str, days: int = TREND_DAYS, tables=(), index_names=()) -> TrendReport:
    """tables / index_names(本次计划涉及的表、现在的索引清单)给了、且判出变慢起点时,再对同表其他语句的历史计划
    找「用过、现在没有」的索引(lostindex.py)。"""
    try:
        sid = int(str(sql_id).strip())
    except ValueError:
        return unavailable()
    rows, err = _try(runner, STAT_SCRIPT, {"sid": sid})
    stats = parse_stats(rows or [])
    stats_note = ("暂不可得(%s)" % err) if err else ("" if stats else "统计视图里没有这条语句(统计清零后还没再执行过)。")
    trows, terr = _try(runner, TREND_SCRIPT, {"sid": sid, "days": days})
    points, resets = hourly(trows or [])
    trend_note = ("暂不可得(%s)" % terr) if terr else ("" if points else "近 %d 天的 WDR 快照里没有这条语句的增量。" % days)
    hrows, herr = _try(runner, HISTORY_SCRIPT, {"sid": sid, "days": days})
    hist = parse_history(hrows or [])
    plan_note = ("暂不可得(%s)" % herr) if herr else ("" if hist else "近 %d 天的逐次执行记录里没有这条语句。" % days)
    jump, shift = find_jump(points), find_shift(points)
    lost, lost_note = ((), "")
    if (jump or shift) and tables:
        import lostindex  # noqa: PLC0415
        lost, lost_note = lostindex.find(runner, str(sid), tables, index_names, hist, days)
    return TrendReport(stats, stats_note, points, resets, jump, trend_note, hist, plan_changes(hist), plan_note,
                       shift=shift, lost=lost, lost_note=lost_note)
