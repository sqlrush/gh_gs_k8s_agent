"""一致性检查眼里的平台时间:与产品同一口径,不用回放自己的 platform_time 换算。

平台给的是真实绝对时刻。产品(common/mgmt/clock.py)把它换成库钟:库钟 = 真实时刻 + 库钟偏移,库钟偏移是登录时测的
「库钟 − UTC」,在回放里等于 +8 小时 + 显示偏移 Δ。换回场景时刻:
    场景时刻 = 此刻场景时刻 + (库钟 − 此刻库钟) = 真实时刻 − T 的真实时刻(场景时钟的锚点)
与 Δ 无关。所以检查只用场景时钟的锚点(T 对应的真实时刻)在「场景时刻 ↔ 真实绝对时刻」之间换算:
回放要是把显示钟点当成绝对时刻(平台时间整体偏 Δ),这里换出来的时刻就与库内同一事实对不上,检查会报出来。
一致性检查默认按题面钟点对齐显示钟点(Δ 一般不为 0),单测另用 Δ = −27900 秒的固定时钟跑一遍。
"""
from __future__ import annotations

import datetime as _dt
import math
from dataclasses import dataclass
from typing import Any, Optional

from .clock import TZ
from .model.platform_time import parse_epoch

UTC = _dt.timezone.utc


@dataclass(frozen=True)
class RealTime:
    anchor: float            # T 对应的真实绝对时刻(epoch 秒)

    @classmethod
    def of(cls, clock) -> "RealTime":
        """场景时钟(SceneClock):anchor_epoch 就是 T 的真实时刻。"""
        return cls(float(clock.anchor_epoch))

    @classmethod
    def of_state(cls, st) -> "RealTime":
        """没有场景时钟时(单测直接给 State):此刻显示钟点的 epoch − 显示偏移 − 此刻场景时刻。"""
        shown = st.now.replace(tzinfo=TZ).timestamp()
        return cls(shown - float(getattr(st, "display_offset", 0.0) or 0.0) - st.t)

    # -- 场景时刻 → 平台写法 ---------------------------------------------------------------

    def epoch(self, t: float) -> float:
        return self.anchor + t

    def epoch_ms(self, t: float) -> int:
        return int(math.floor(self.epoch(t) * 1000.0))

    def utc(self, t: float) -> _dt.datetime:
        return _dt.datetime.fromtimestamp(self.epoch(t), UTC)

    def iso_z(self, t: float) -> str:
        return self.utc(t).strftime("%Y-%m-%dT%H:%M:%SZ")

    def iso_ms_z(self, t: float) -> str:
        at = self.utc(t)
        return at.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (at.microsecond // 1000)

    def utc_date(self, t: float) -> str:
        return self.utc(t).strftime("%Y-%m-%d")

    # -- 平台写法 → 场景时刻 ---------------------------------------------------------------

    def scene(self, seconds: float) -> float:
        """真实绝对时刻(epoch 秒)→ 场景时刻。"""
        return float(seconds) - self.anchor

    def scene_ms(self, ms: float) -> float:
        return self.scene(float(ms) / 1000.0)

    def scene_text(self, value: Any) -> Optional[float]:
        """平台时间(毫秒数、带时区的串;无时区串按 UTC)→ 场景时刻;认不出返回 None。"""
        seconds = parse_epoch(value)
        return None if seconds is None else self.scene(seconds)
