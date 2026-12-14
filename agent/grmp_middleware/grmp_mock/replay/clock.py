"""场景时钟:场景时刻 t(相对提问时刻 T 的秒数)= 真实现在 − 锚点;显示钟点 = 真实时刻 + 显示偏移 Δ。

- 锚点 = mock 启动的真实时刻(也可由锚点文件指定,便于重放同一场)。场景时刻随真实时钟 1:1 推进。
- 显示偏移 Δ(2026-12-09 起):让模型看到的钟点对齐题面钟点 question_clock。Δ = 当天(真实时间的那一天)
  question_clock − 启动时刻,取整到 15 分钟,所以显示的 T 与题面钟点相差不超过 7.5 分钟;题面钟点比现在晚
  也取当天(库时钟领先本机),日期与智能体环境里的「今天」一致。--scene-clock real 时 Δ = 0(显示真实钟点)。
- 被测容器的时钟是真实 UTC,技能算的 db_offset(db_now − 容器 UTC,取整到 15 分钟)= +8 小时 + Δ。
  Δ 是 15 分钟的整数倍,取整不丢东西,「15m-ago」这类相对写法照样换算对。
- 锚点文件(共享卷)的 anchor_epoch 写**显示**锚点:读锚点的一方按它把 {{T-40m}} 这类相对写法渲染成显示钟点;
  另记 real_epoch、display_offset_s,mock 重启时沿用同一个 T 与 Δ。旧格式(只有 anchor_epoch)按 Δ = 0 读。
- 对外的时间一律是不带时区的本地时间(naive datetime),由格式化层按列类型决定写法。
"""
from __future__ import annotations

import datetime as _dt
import json
import math
import os
import pathlib
import time
from typing import Callable, NamedTuple, Optional

from .timespec import clock_seconds

TZ_NAME = "Asia/Shanghai"
TZ = _dt.timezone(_dt.timedelta(hours=8), TZ_NAME)
OFFSET_STEP_S = 900.0              # 显示偏移取整的步长:db_offset 按 15 分钟取整


class Anchor(NamedTuple):
    real_epoch: float              # 提问时刻 T 对应的真实时刻
    display_offset: float          # 显示钟点 − 真实时刻(秒,15 分钟的整数倍)


class SceneClock:
    """不可变:锚点与显示偏移定下来就不变;now_fn 可注入,单测用固定时钟。"""

    def __init__(self, anchor_epoch: float, now_fn: Callable[[], float] = time.time, display_offset: float = 0.0):
        self._anchor = float(anchor_epoch)
        self._now_fn = now_fn
        self._offset = float(display_offset)

    @property
    def anchor_epoch(self) -> float:
        """T 对应的真实时刻。"""
        return self._anchor

    @property
    def display_offset(self) -> float:
        return self._offset

    def now(self) -> float:
        """此刻的场景时刻(秒,T 之后为正)。真实时钟回拨时不倒退到锚点之前太多 —— 照实返回,由调用方决定。"""
        return self._now_fn() - self._anchor

    def epoch(self, t: float) -> float:
        """场景时刻 → 显示钟点的 epoch(模型看到的那个时刻)。"""
        return self._anchor + self._offset + t

    def local(self, t: float) -> _dt.datetime:
        """场景时刻 → 东八区显示钟点(naive)。"""
        return _dt.datetime.fromtimestamp(self.epoch(t), TZ).replace(tzinfo=None)

    def scene_of_local(self, local: _dt.datetime) -> float:
        """东八区显示钟点(naive 或带时区)→ 场景时刻。窗口参数(起止时间)要用。"""
        aware = local if local.tzinfo else local.replace(tzinfo=TZ)
        return aware.timestamp() - self._anchor - self._offset


def aligned_offset(real_epoch: float, question_clock: Optional[str], step: float = OFFSET_STEP_S) -> float:
    """显示偏移 Δ:真实时间那一天的 question_clock − real_epoch,取整到 step。没有题面钟点 → 0。"""
    if not question_clock:
        return 0.0
    real = _dt.datetime.fromtimestamp(float(real_epoch), TZ)
    midnight = real.replace(hour=0, minute=0, second=0, microsecond=0)
    target = midnight + _dt.timedelta(seconds=clock_seconds(question_clock))
    gap = (target.timestamp() - float(real_epoch)) / step
    # 就近取整;题面钟点贴着午夜时,取整可能把显示的 T 推到前一天或后一天 —— 改取另一侧,日期保持当天
    for k in sorted({round(gap), math.floor(gap), math.ceil(gap)}, key=lambda n: (abs(n - gap), n)):
        if (real + _dt.timedelta(seconds=k * step)).date() == target.date():
            return float(k * step)
    return float(round(gap) * step)


def clock_for(anchor: Optional[Anchor], now_epoch: float, question_clock: Optional[str]) -> SceneClock:
    """已有锚点(mock 重启)就沿用;没有就以 now_epoch 为 T,按 question_clock 定显示偏移(None 表示不对齐)。"""
    if anchor is not None:
        return SceneClock(anchor.real_epoch, display_offset=anchor.display_offset)
    return SceneClock(now_epoch, display_offset=aligned_offset(now_epoch, question_clock))


def anchor_payload(clock: SceneClock, question_clock: Optional[str] = None) -> dict:
    return {
        "anchor_epoch": clock.epoch(0.0),
        "anchor_local": clock.local(0).strftime("%Y-%m-%d %H:%M:%S"),
        "tz": TZ_NAME,
        "real_epoch": clock.anchor_epoch,
        "display_offset_s": clock.display_offset,
        "question_clock": question_clock,
    }


def write_anchor(path: pathlib.Path, clock: SceneClock, question_clock: Optional[str] = None) -> None:
    """原子写:先写临时文件再改名,验证阶段不会读到半个 JSON。"""
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(anchor_payload(clock, question_clock), ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def read_anchor(path: pathlib.Path) -> Optional[Anchor]:
    """已有的锚点文件(重启 mock 时沿用同一个 T 与显示偏移);读不到或格式不对返回 None。"""
    try:
        data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
        if "real_epoch" in data:
            return Anchor(float(data["real_epoch"]), float(data.get("display_offset_s") or 0.0))
        return Anchor(float(data["anchor_epoch"]), 0.0)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
