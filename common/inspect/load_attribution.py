"""告警口径不一致时的库外负荷归因记录(设计 §3.5 metric_mismatch、§3.7 第 6 条「主机 CPU 与库内 CPU」混淆对)。

**为什么要有。** 主机 CPU 告警核实为口径不一致(平台 96%、库内 33%)时,根因在库外:常见的是备份或平台任务在跑。
第 1 轮已取到备份列表、备份策略、任务与操作日志,但它们只陈述事实(某备份 09:30 开始、仍在运行),不带「它让主机 CPU
抬高了多少」—— 证据门要一条点名根因对象、写明因果(突增 / 导致一类)的实测记录才放行确证,模型凑不出来,只能交潜在根因。
这里由程序把两侧实测对齐,合成这条记录;**对不上就不记,不硬凑**:

  1. 只认 CPU 百分比口径:告警核实为 metric_mismatch、平台有这条主机 CPU 曲线、库内那一半是库内 CPU(时间模型占核比例);
  2. 主机侧确实抬升了:曲线峰值比告警前基线高出至少 MIN_RISE_PCT 个百分点;
  3. 库内侧没跟着涨:库内 CPU 此刻比主机基线高出不到抬升量的 DB_SHARE_MAX —— 否则库内自己也有份,不能全记到库外;
  4. 抬升起点 = 曲线上第一个越过「基线与峰值中点」的点(主机与库内之差从这一刻起拉开);
  5. 同一时段在跑的备份 / 平台任务:开始时刻与抬升起点相差不超过容差(两个平台采集周期,至少 MIN_TOLERANCE_S 秒),
     且在抬升起点时还没结束。备份优先,其次任务,同类取起点最近的。
  6. 对上的是备份、且第 1 轮取到了自动备份策略时,带上策略里的全量备份窗口(备份为什么在这个钟点跑);
     操作日志里有改备份策略的操作时,再带上最近一次是什么时间、谁(操作人)改的(按平台记录写清「谁改的」)。
记录的 source 是 SOURCE(管控接口一类来源:主机曲线与备份 / 任务都来自管控平台;库内 CPU 那一半另有自己的 sql: 实测),
对象是备份 id / 任务 id,时刻是抬升起点,落因果证据槽。
"""
from __future__ import annotations

import dataclasses
import re
import statistics
from datetime import datetime
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from . import alert_metrics as am
from .facts import SLOT_CAUSE, Fact

SOURCE = "api:inspect.external_load"
METRIC = "host_db_cpu_gap_pct"
MIN_RISE_PCT = 10.0
DB_SHARE_MAX = 0.25
MIN_TOLERANCE_S = 120.0
MISMATCH = "metric_mismatch"
_TS = "%Y-%m-%d %H:%M:%S"
_BACKUP_LABEL = {"auto": "自动备份", "manual": "手动备份"}
_POLICY_OPERATION = re.compile(r"backup_?policy|备份策略", re.I)


@dataclasses.dataclass(frozen=True)
class Event:
    kind: str           # backup / task
    ident: str
    label: str
    start: str
    end: str

    @property
    def text(self) -> str:
        tail = "仍在运行" if not self.end else "%s 结束" % self.end
        what = "%s（backup_id %s" % (self.label, self.ident) if self.kind == "backup" else \
            "平台任务「%s」（job_id %s" % (self.label, self.ident)
        return "%s，%s 开始，%s）" % (what, self.start, tail)


def _time(text: Any) -> Optional[datetime]:
    try:
        return datetime.strptime(str(text or "")[:19], _TS)
    except ValueError:
        return None


def _cpu_pair(verdict: Any) -> Tuple[Any, Any]:
    """(平台主机 CPU 曲线, 库内 CPU 那一半):不是口径不一致、或不是 CPU 百分比口径时为 (None, None)。"""
    if str(getattr(verdict, "verdict", "")) != MISMATCH:
        return None, None
    curve, half = getattr(verdict, "curve", None), getattr(verdict, "half", None)
    if curve is None or half is None or getattr(half, "value", None) is None:
        return None, None
    if getattr(half, "key", "") != am.PROBE_DB_CPU or "cpu" not in str(curve.metric).lower():
        return None, None
    return curve, half


def _base(curve: Any) -> float:
    if curve.base is not None:
        return float(curve.base)
    head = [v for _t, v in curve.points[:max(1, len(curve.points) // 3)]]
    return float(statistics.median(head))


def onset_of(curve: Any, base: float) -> str:
    """曲线上第一个越过基线与峰值中点的点(没有返回空串)。"""
    mid = base + (float(curve.peak) - base) / 2.0
    return next((t for t, v in curve.points if v >= mid and _time(t) is not None), "")


def tolerance_s(curve: Any) -> float:
    """两个平台采集周期(相邻点间隔的中位数),至少 MIN_TOLERANCE_S 秒。"""
    stamps = [_time(t) for t, _v in curve.points]
    gaps = [(b - a).total_seconds() for a, b in zip(stamps, stamps[1:]) if a is not None and b is not None and b > a]
    return max(MIN_TOLERANCE_S, 2.0 * statistics.median(gaps)) if gaps else MIN_TOLERANCE_S


def _rows(probe: Any, name: str) -> Sequence[Mapping[str, Any]]:
    for out in getattr(probe, "outcomes", ()) or ():
        fact = getattr(out, "fact", None)
        if fact is not None and out.probe == name:
            return list(fact.values.get("rows") or ())
    return []


def events(probe: Any) -> List[Event]:
    """第 1 轮取到的备份与平台任务(台账事实里留的前几行),换成统一的起止。"""
    out = [Event("backup", str(r.get("backup_id") or ""), _BACKUP_LABEL.get(str(r.get("type") or ""),
                                                                          "%s 备份" % (r.get("type") or "")),
                 str(r.get("begin_time") or ""), str(r.get("end_time") or ""))
           for r in _rows(probe, "backups")]
    out += [Event("task", str(r.get("job_id") or ""), str(r.get("name") or ""), str(r.get("created_at") or ""),
                  str(r.get("ended_at") or "")) for r in _rows(probe, "tasks")]
    return [e for e in out if e.ident and _time(e.start) is not None]


def _policy_tail(probe: Any, event: Event) -> str:
    if event.kind != "backup":
        return ""
    window = next((str(r.get("backup_window") or "") for r in _rows(probe, "backup_policy") if r.get("backup_window")),
                  "")
    tail = "；按自动备份策略，全量备份窗口为 %s（平台显示钟点）" % window if window else ""
    changed = policy_change(probe)
    return tail + ("；备份策略最近一次修改：%s（平台操作日志）" % changed if changed else "")


def policy_change(probe: Any) -> str:
    """操作日志里最近一次改备份策略的操作(时间、操作人、操作名、结果);没有为空串。"""
    from .platform_probe import operation_line
    rows = [r for r in _rows(probe, "operations") if _POLICY_OPERATION.search(str(r.get("trace_name") or ""))]
    return operation_line(max(rows, key=lambda r: str(r.get("occur_time") or ""))) if rows else ""


def _aligned(found: Sequence[Event], onset: str, tol: float) -> Optional[Event]:
    at = _time(onset)
    fit = []
    for e in found:
        gap = abs((_time(e.start) - at).total_seconds())
        ended = _time(e.end)
        if gap <= tol and (ended is None or ended >= at):
            fit.append((e.kind != "backup", gap, e))
    return min(fit, key=lambda f: (f[0], f[1]))[2] if fit else None


def attribute(verdict: Any, probe: Any) -> Optional[Fact]:
    """告警核实结果 + 第 1 轮平台探查结果 → 归因记录;对不上返回 None。"""
    curve, half = _cpu_pair(verdict)
    if curve is None:
        return None
    base = _base(curve)
    rise = float(curve.peak) - base
    if rise < MIN_RISE_PCT or float(half.value) - base > DB_SHARE_MAX * rise:
        return None
    onset = onset_of(curve, base)
    tol = tolerance_s(curve)
    event = _aligned(events(probe), onset, tol) if onset else None
    if event is None:
        return None
    gap = round(float(curve.now_value) - float(half.value), 1)
    lag = abs((_time(event.start) - _time(onset)).total_seconds())
    summary = ("主机 CPU 自 %s 起突增，比库内口径高出约 %.0f 个百分点：平台%s由告警前约 %s%% 升到 %s%%（%s），"
               "库内 CPU 此刻 %s%%；与%s同时开始（相差 %.0f 秒，容差 %.0f 秒）" % (
                   onset[11:16], gap, curve.metric, _num(base), _num(curve.now_value), curve.now_at, _num(half.value),
                   event.text, lag, tol)) + _policy_tail(probe, event)
    values = {"metric": METRIC, "gap_pct": gap, "onset": onset, "base_pct": round(base, 1),
              "host_now_pct": float(curve.now_value), "db_now_pct": float(half.value), "tolerance_s": round(tol),
              "event": dataclasses.asdict(event), "objects": [event.ident, event.label]}
    return Fact(SOURCE, summary, SLOT_CAUSE, at=onset, values=values)


def _num(value: Any) -> str:
    v = round(float(value), 1)
    return str(int(v)) if v.is_integer() else "%.1f" % v


__all__ = ["MIN_RISE_PCT", "SOURCE", "Event", "attribute", "events", "onset_of", "policy_change", "tolerance_s"]
