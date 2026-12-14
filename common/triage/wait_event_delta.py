"""窗口模式首诊与时段对比(diagnose.py compare)共用:IO 类等待事件两段的次数与单次耗时(1.6.2)。

**为什么要有。** 首诊和 compare 原先只有等待类级别的增量(IO 等待涨了多少毫秒),看不出是「读写次数多了」
还是「每次读写变慢了」,两者处置完全不同:次数多了要去找多读写的语句;次数基本持平、单次 IO 耗时暴涨,
是存储侧响应变慢(同一存储上的其他负载、主机 IO 争用等库外原因)的通用特征 —— 数据库侧没有可直接处置的对象,
要靠主机 / 存储侧的监控确认。

**取数。** 两段各取一次 waitevent.events(与 gaussdb-waitevent 同一条脚本:按具体事件聚合的窗口增量,
waits 是次数、wait_us 是累计微秒),取数宽度 EVENT_TOP 足以覆盖全部非空闲事件;首诊另取基线段的
waitevent.instance_time,供时间模型按「相对基线的增量」判主瓶颈(time_model.rebase_on_baseline)。
基线是紧挨在前、快照个数相同的一段(winsnap),两段按累计量直接比较,与 compare 的等待类增量同一口径。

**特征判定。** 同一 IO 事件:基线段次数不少于 MIN_BASE_WAITS(太少时单次耗时不稳)、故障段累计等待不少于
MIN_CUR_WAIT_MS(太小是噪声)、两段次数之比在 [1/COUNT_FLAT_RATIO, COUNT_FLAT_RATIO] 之间(基本持平)、
单次耗时不低于基线的 LATENCY_SURGE_RATIO 倍(暴涨)。命中时那条实测作潜在根因候选(TITLE,missing 写 MISSING),
不给数据库侧处置。没命中、但 IO 是相对基线涨得最多的一类时,两段的次数与单次耗时照样记一条,供模型判断。

首诊的三项取数各自带着两段快照号返回(Fetched):哪项超时都不影响其余两项,也不影响摘要里拼时段对比命令。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..grmp.safe_call import SafeResult, format_unavailable, safe_run
from . import time_model

EVENTS_SCRIPT = "waitevent.events"
TIME_SCRIPT = "waitevent.instance_time"
EVENT_TOP = 200                       # 非空闲等待事件总共一两百个,取这么宽才不会截掉基线里的同名事件
CUR_EVENTS, BASE_EVENTS, BASE_TIME = "triage.wait_events_cur", "triage.wait_events_base", "triage.instance_time_base"
TASK_KEYS = (CUR_EVENTS, BASE_EVENTS, BASE_TIME)
COMPARE_JOB_KEYS = ("cur_events", "base_events")

SOURCE = "triage.time_model"          # 首诊里记在时间模型名下:与等待类增量同属时间模型,摘要照常列出
COMPARE_SOURCE = "compare.wait_event_delta"
IO_CLASS = "IO_EVENT"
METRIC_ROWS = "io_event_delta"        # 两段次数 / 单次耗时(没命中特征)
METRIC_SURGE = "io_latency_surge"     # 命中「次数持平、单次暴涨」:潜在根因候选

COUNT_FLAT_RATIO = 1.3                # 两段次数之比在 1/1.3 ~ 1.3 之间算基本持平
LATENCY_SURGE_RATIO = 3.0             # 单次耗时不低于基线的 3 倍算暴涨
MIN_BASE_WAITS = 100                  # 基线段次数太少,单次耗时不稳,不判
MIN_CUR_WAIT_MS = 1000.0              # 故障段该事件累计等待不到 1 秒,是噪声,不判
MAX_ROWS = 3                          # 一条证据最多列几个事件

TITLE = "单次 IO 变慢而读写量持平：存储侧响应变慢（库外争用）"
MISSING = "需主机 / 存储侧监控确认"
FEATURE = "存储侧响应变慢（库外争用）的特征"
# 候选的复核处置(数据库侧没有可直接处置的对象,只给核对存储侧的复查;不给断开、调参这类库内动作)
REVIEW_TEXT = ("请主机 / 存储运维按所问时段核对这台库所在主机与存储的 IO 响应时间、队列深度，以及同一存储上的其他负载"
               "（备份、批量拷贝、其他库等），确认是否有库外争用；数据库侧没有可直接处置的对象。")
REVIEW_VERIFY = "存储侧监控显示同一时段 IO 响应变慢、并能对上其他负载时即可确认；对不上时回到库内，按读写次数多的语句排查。"
REVIEW_RISK = "只读核查，不改动数据库和存储配置。"
BASIS = "IO 类等待事件两段对比：读写次数基本持平，单次 IO 耗时上涨。"   # 处置的选择理由(只复述证据里的特征)


def _num(value: Any) -> Optional[float]:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _ms(value: Optional[float]) -> str:
    return "-" if value is None else "%.2f" % value


@dataclass(frozen=True)
class EventDelta:
    """同一等待事件在基线段与故障段的次数、累计等待(毫秒)。"""
    wait_class: str
    event: str
    cur_waits: int
    base_waits: int
    cur_ms: float
    base_ms: float

    @property
    def cur_avg_ms(self) -> Optional[float]:
        return self.cur_ms / self.cur_waits if self.cur_waits > 0 else None

    @property
    def base_avg_ms(self) -> Optional[float]:
        return self.base_ms / self.base_waits if self.base_waits > 0 else None

    @property
    def count_ratio(self) -> Optional[float]:
        return self.cur_waits / self.base_waits if self.base_waits > 0 else None

    @property
    def avg_ratio(self) -> Optional[float]:
        cur, base = self.cur_avg_ms, self.base_avg_ms
        return cur / base if cur is not None and base else None

    @property
    def latency_surge(self) -> bool:
        """次数基本持平、单次耗时暴涨。"""
        counts, avg = self.count_ratio, self.avg_ratio
        return (self.base_waits >= MIN_BASE_WAITS and self.cur_ms >= MIN_CUR_WAIT_MS
                and counts is not None and 1 / COUNT_FLAT_RATIO <= counts <= COUNT_FLAT_RATIO
                and avg is not None and avg >= LATENCY_SURGE_RATIO)

    def text(self) -> str:
        times = "（%.1f 倍）" % self.avg_ratio if self.avg_ratio is not None else ""
        return "%s 次数 %d→%d、单次 %s→%s ms%s" % (self.event, self.base_waits, self.cur_waits,
                                              _ms(self.base_avg_ms), _ms(self.cur_avg_ms), times)

    def to_dict(self) -> Dict[str, Any]:
        rnd = lambda v, n=3: round(v, n) if v is not None else None  # noqa: E731
        return {"wait_class": self.wait_class, "event": self.event, "base_waits": self.base_waits,
                "cur_waits": self.cur_waits, "base_ms": rnd(self.base_ms, 2), "cur_ms": rnd(self.cur_ms, 2),
                "base_avg_ms": rnd(self.base_avg_ms), "cur_avg_ms": rnd(self.cur_avg_ms),
                "count_ratio": rnd(self.count_ratio, 2), "avg_ratio": rnd(self.avg_ratio, 2),
                "latency_surge": self.latency_surge}


def _index(rows: Sequence[Mapping[str, Any]], wait_class: str) -> Dict[str, Tuple[int, float]]:
    """该类等待事件 → (次数, 累计毫秒);读数无效或为负(计数倒退)的事件不比。"""
    out: Dict[str, Tuple[int, float]] = {}
    for row in rows or ():
        if str(row.get("wait_class") or "").strip().upper() != wait_class:
            continue
        event = str(row.get("event") or "").strip()
        waits, wait_us = _num(row.get("waits")), _num(row.get("wait_us"))
        if not event or waits is None or wait_us is None or waits < 0 or wait_us < 0:
            continue
        out[event] = (int(waits), wait_us / 1000.0)
    return out


def event_deltas(cur_rows: Sequence[Mapping[str, Any]], base_rows: Sequence[Mapping[str, Any]],
                 wait_class: str = IO_CLASS) -> Tuple[EventDelta, ...]:
    """故障段出现的该类事件逐个对上基线段(基线段没有 = 基线段没等过,按 0),按故障段累计等待降序。"""
    cur, base = _index(cur_rows, wait_class), _index(base_rows, wait_class)
    found = [EventDelta(wait_class, event, waits, base.get(event, (0, 0.0))[0], ms, base.get(event, (0, 0.0))[1])
             for event, (waits, ms) in cur.items()]
    return tuple(sorted(found, key=lambda d: (-d.cur_ms, d.event)))


def surges(deltas: Sequence[EventDelta]) -> Tuple[EventDelta, ...]:
    return tuple(d for d in deltas if d.latency_surge)


def _fields(deltas: Sequence[EventDelta], cur_window: Sequence[int], base_window: Sequence[int]) -> Dict[str, Any]:
    """一条证据的字段:命中特征的事件排前面,最多列 MAX_ROWS 个;值 / 基线是头一个事件故障段 / 基线段的单次耗时。"""
    hits = surges(deltas)
    shown = (*hits, *(d for d in deltas if d not in hits))[:MAX_ROWS]
    lead = shown[0]
    span = "（故障段快照 %d→%d vs 基线段快照 %d→%d，基线→故障段）" % (*cur_window, *base_window)
    summary = "IO 类等待事件两段对比%s：%s" % (span, "；".join(d.text() for d in shown))
    if hits:
        summary += ("。读写次数基本持平（两段之比在 %.2f～%.2f 倍之间）而单次 IO 耗时涨到基线的 %.1f 倍以上：%s"
                    % (1 / COUNT_FLAT_RATIO, COUNT_FLAT_RATIO, min(d.avg_ratio for d in hits), FEATURE))
    return {"category": "wait", "summary": summary, "metric": METRIC_SURGE if hits else METRIC_ROWS,
            "value": round(lead.cur_avg_ms, 3) if lead.cur_avg_ms is not None else None,
            "baseline": round(lead.base_avg_ms, 3) if lead.base_avg_ms is not None else None,
            "objects": tuple(d.event for d in (hits or shown))}


# ---------------------------------------------------------------- 首诊(窗口模式、有基线)

@dataclass(frozen=True)
class Fetched:
    """一项取数的结果,带着两段快照号(哪项超时都不丢快照号)。"""
    cur_window: Tuple[int, int]
    base_window: Tuple[int, int]
    result: SafeResult


def tasks(runner: Any, cur_window: Tuple[int, int], base_window: Tuple[int, int]) -> Dict[str, Callable[[], Fetched]]:
    """首诊并发任务:两段等待事件(取宽)、基线段 instance_time。"""
    def fetch(script: str, window: Tuple[int, int], extra: Mapping[str, Any]) -> Callable[[], Fetched]:
        return lambda: Fetched(tuple(cur_window), tuple(base_window),
                               safe_run(runner, script, {"b": int(window[0]), "e": int(window[1]), **extra}))
    return {CUR_EVENTS: fetch(EVENTS_SCRIPT, cur_window, {"top": EVENT_TOP}),
            BASE_EVENTS: fetch(EVENTS_SCRIPT, base_window, {"top": EVENT_TOP}),
            BASE_TIME: fetch(TIME_SCRIPT, base_window, {})}


@dataclass(frozen=True)
class WindowBaseline:
    """首诊取到的基线对比原料;rows 为 None 表示那一项没取到。"""
    cur_window: Tuple[int, int]
    base_window: Tuple[int, int]
    cur_events: Optional[Tuple[Dict[str, Any], ...]] = None
    base_events: Optional[Tuple[Dict[str, Any], ...]] = None
    base_time: Optional[Tuple[Dict[str, Any], ...]] = None
    unavailable: Tuple[str, ...] = ()       # 取数失败的单项降级说明(由首诊并入 skipped)

    @property
    def io_events(self) -> Tuple[EventDelta, ...]:
        if self.cur_events is None or self.base_events is None:
            return ()
        return event_deltas(self.cur_events, self.base_events)


def observe(raw: Mapping[str, Any]) -> Optional[WindowBaseline]:
    """从首诊结果里取出三项;一项都没有(没有基线,或全部超时)时为 None。"""
    got = {key: raw[key] for key in TASK_KEYS if isinstance(raw.get(key), Fetched)}
    if not got:
        return None
    first = next(iter(got.values()))

    def rows(key: str) -> Optional[Tuple[Dict[str, Any], ...]]:
        item = got.get(key)
        return tuple(item.result.rows) if item is not None and item.result.ok else None

    return WindowBaseline(first.cur_window, first.base_window, rows(CUR_EVENTS), rows(BASE_EVENTS), rows(BASE_TIME),
                          unavailable=tuple(format_unavailable([item.result for item in got.values()])))


def rebase(model: time_model.TimeModelSummary, baseline: Optional[WindowBaseline],
           cur_time_rows: Sequence[Mapping[str, Any]], cur_wait_rows: Sequence[Mapping[str, Any]]):
    """有基线时主瓶颈按相对基线的增量判(time_model.rebase_on_baseline);故障段等待事件优先用取宽的那份。"""
    if baseline is None:
        return model
    waits = baseline.cur_events if baseline.cur_events is not None else cur_wait_rows
    return time_model.rebase_on_baseline(model, cur_time_rows, waits, baseline.base_time or (),
                                         baseline.base_events or (), window=baseline.cur_window,
                                         baseline=baseline.base_window)


def evidence(baseline: Optional[WindowBaseline], model: time_model.TimeModelSummary) -> Tuple[Dict[str, Any], ...]:
    """首诊证据(字段字典,编号由首诊统一分配):命中特征,或 IO 是相对基线涨得最多的一类时记一条。
    跨过实例重启或计数倒退时两段的差值不可比,不记。"""
    if model.crosses_restart or model.counters_decreased:
        return ()
    deltas = baseline.io_events if baseline is not None else ()
    if not deltas or not (surges(deltas) or model.dominant_wait_class == IO_CLASS):
        return ()
    return ({"source": SOURCE, **_fields(deltas, baseline.cur_window, baseline.base_window)},)


def shift_rows(rows: Sequence[Any]) -> List[Any]:
    """候选的量级佐证:时间模型那条「相对基线涨得最多的一类」(只取最后一条)。"""
    return [it for it in rows if it.metric == time_model.SHIFT_METRIC][-1:]


# ---------------------------------------------------------------- 时段对比(diagnose.py compare)

def compare_jobs(runner: Any, cur_b: int, cur_e: int, base_b: int, base_e: int) -> Dict[str, Callable[[], SafeResult]]:
    return {
        "cur_events": lambda: safe_run(runner, EVENTS_SCRIPT, {"b": cur_b, "e": cur_e, "top": EVENT_TOP}),
        "base_events": lambda: safe_run(runner, EVENTS_SCRIPT, {"b": base_b, "e": base_e, "top": EVENT_TOP}),
    }


def compare_evidence(deltas: Sequence[EventDelta], cur_window: Sequence[int], base_window: Sequence[int]) -> List[Any]:
    """时段对比的台账证据:有 IO 事件就记一条(命中特征时指标为 METRIC_SURGE,作潜在根因候选)。"""
    if not deltas:
        return []
    from ..evidence.ledger import EvidenceItem     # 台账模块会反过来导入首诊包,这里延迟导入
    return [EvidenceItem(id="", source=COMPARE_SOURCE, kind="measured", confirmed=True,
                         **_fields(deltas, cur_window, base_window))]


def compare_lines(deltas: Sequence[EventDelta]) -> List[str]:
    """时段对比 Markdown 里的事件级行。"""
    if not deltas:
        return []
    hits = surges(deltas)
    shown = (*hits, *(d for d in deltas if d not in hits))[:MAX_ROWS]
    lines = ["- **IO 等待事件（次数 / 单次耗时，基线→故障段）**：" + "；".join(d.text() for d in shown)]
    if hits:
        lines.append("- 读写次数基本持平而单次 IO 耗时暴涨（%s）：%s，%s"
                     % ("、".join(d.event for d in hits), FEATURE, MISSING))
    return lines
