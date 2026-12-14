"""时间序列的两个基本件:Curve(某时刻的值)与它的积分(累计计数器)。

世界文件里的写法(时刻用 timespec 的写法):
  3000                                     常数
  [[T-2h, 10], [T-10m, 10], [T-9m54s, 160]] 折线:点与点之间线性插值,两端外延保持端点值
  {step: [[T-14h, 0], [T-14h, 1]]}          阶梯:每个点起取该点的值,直到下一个点
  {points: [...], step: true}               同上的完整写法

计数器 = 速率曲线的积分:counter(t) = ∫_{起点}^{t} rate。阶梯与折线都有闭式积分,
任意时刻求值是 O(log n)。
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from typing import Any, List, Optional, Sequence, Tuple

from . import timespec


class CurveError(ValueError):
    """曲线写法不对。"""


@dataclass(frozen=True)
class Curve:
    points: Tuple[Tuple[float, float], ...]
    step: bool = False
    _ts: Tuple[float, ...] = field(default=(), repr=False, compare=False)
    _cum: Tuple[float, ...] = field(default=(), repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.points:
            raise CurveError("曲线至少要一个点")
        ts = tuple(p[0] for p in self.points)
        if any(b < a for a, b in zip(ts, ts[1:])):
            raise CurveError("曲线的点要按时间先后排:%r" % (ts,))
        object.__setattr__(self, "_ts", ts)
        object.__setattr__(self, "_cum", self._cumulative())

    @classmethod
    def constant(cls, value: float) -> "Curve":
        return cls(((0.0, float(value)),), step=True)

    def _cumulative(self) -> Tuple[float, ...]:
        out = [0.0]
        for (t0, v0), (t1, v1) in zip(self.points, self.points[1:]):
            width = t1 - t0
            seg = v0 * width if self.step else (v0 + v1) * width / 2.0
            out.append(out[-1] + seg)
        return tuple(out)

    def value(self, t: float) -> float:
        pts = self.points
        if t < pts[0][0]:
            return pts[0][1]
        if t >= pts[-1][0]:
            return pts[-1][1]
        # 同一时刻有两个点(跳变)时,bisect_right 落在最后一个上:跳变时刻取跳变后的值
        return self._at_index(t)

    def _at_index(self, t: float) -> float:
        i = bisect.bisect_right(self._ts, t) - 1
        t0, v0 = self.points[i]
        if self.step or i + 1 >= len(self.points):
            return v0
        t1, v1 = self.points[i + 1]
        if t1 == t0:
            return v1
        return v0 + (v1 - v0) * (t - t0) / (t1 - t0)

    def antiderivative(self, t: float) -> float:
        """F(t) = ∫_{第一个点}^{t} value;t 早于第一个点时为负(按首值外延)。"""
        pts = self.points
        if t <= pts[0][0]:
            return pts[0][1] * (t - pts[0][0])
        if t >= pts[-1][0]:
            return self._cum[-1] + pts[-1][1] * (t - pts[-1][0])
        i = bisect.bisect_right(self._ts, t) - 1
        t0, v0 = pts[i]
        if self.step:
            return self._cum[i] + v0 * (t - t0)
        t1, v1 = pts[i + 1]
        vt = v0 if t1 == t0 else v0 + (v1 - v0) * (t - t0) / (t1 - t0)
        return self._cum[i] + (v0 + vt) * (t - t0) / 2.0

    def integral(self, t0: float, t1: float) -> float:
        return self.antiderivative(t1) - self.antiderivative(t0)

    def breakpoints(self) -> Tuple[float, ...]:
        return self._ts

    def scaled(self, factor: float) -> "Curve":
        return Curve(tuple((t, v * factor) for t, v in self.points), self.step)

    def shifted(self, delta: float) -> "Curve":
        return Curve(tuple((t + delta, v) for t, v in self.points), self.step)

    def max_between(self, t0: float, t1: float) -> float:
        inner = [v for t, v in self.points if t0 <= t <= t1]
        return max([self.value(t0), self.value(t1)] + inner)


def parse(spec: Any, question_clock: Optional[str] = None, default_step: bool = False) -> Curve:
    """世界文件里的曲线写法 → Curve。"""
    if isinstance(spec, Curve):
        return spec
    if isinstance(spec, bool):
        raise CurveError("曲线不能是布尔值")
    if isinstance(spec, (int, float)):
        return Curve.constant(spec)
    step = default_step
    pts = spec
    if isinstance(spec, dict):
        if "step" in spec and isinstance(spec["step"], list):
            step, pts = True, spec["step"]
        elif "linear" in spec:
            step, pts = False, spec["linear"]
        elif "points" in spec:
            step, pts = bool(spec.get("step", default_step)), spec["points"]
        elif "value" in spec:
            return Curve.constant(float(spec["value"]))
        else:
            raise CurveError("认不出的曲线写法:%r" % (spec,))
    if not isinstance(pts, list) or not pts:
        raise CurveError("曲线的点要写成非空列表:%r" % (spec,))
    return Curve(tuple(_point(p, question_clock) for p in pts), step)


def _point(p: Any, question_clock: Optional[str]) -> Tuple[float, float]:
    if not isinstance(p, (list, tuple)) or len(p) != 2:
        raise CurveError("曲线的点要写成 [时刻, 值]:%r" % (p,))
    return timespec.at(p[0], question_clock), float(p[1])


def sum_values(curves: Sequence[Curve], t: float) -> float:
    return sum(c.value(t) for c in curves)


def sum_integrals(curves: Sequence[Curve], t0: float, t1: float) -> float:
    return sum(c.integral(t0, t1) for c in curves)


def union_breakpoints(curves: Sequence[Curve]) -> List[float]:
    out = set()
    for c in curves:
        out.update(c.breakpoints())
    return sorted(out)
