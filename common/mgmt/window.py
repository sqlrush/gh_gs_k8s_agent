"""高层函数的时间窗:巡检给数据库时钟的起止,这里补缺省、校验、按登记的 max_window_hours 截断。

**为什么截而不是拒。** 平台对时间窗有上限(登记里的 limits.max_window_hours,中间件也按它把关),巡检要的是
「最近这段」的证据:超了就截成离终点最近的上限窗口,在 note 里写明截了多少 —— 比整个调用失败、这一项写进
「查不了的部分」更有用。起点晚于终点、时间写法看不懂才是调用方的错,报参数不合法。
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
from typing import Optional

from . import clock as _clock


class WindowError(ValueError):
    """时间窗不合法(写法看不懂、起点晚于终点)。高层函数把它报成 bad_params。"""


@dataclasses.dataclass(frozen=True)
class Window:
    """数据库时钟的 [start, end];note 说明补了缺省或截断(没有则为空串)。"""

    start: _dt.datetime
    end: _dt.datetime
    note: str = ""

    @property
    def start_text(self) -> str:
        return _clock.text(self.start)

    @property
    def end_text(self) -> str:
        return _clock.text(self.end)

    def contains(self, db_text: Optional[str]) -> bool:
        """库钟文本落不落在窗内(含两端);认不出的时间不算在内。"""
        at = _clock.parse_db(db_text)
        return at is not None and self.start <= at <= self.end

    def overlaps(self, first: Optional[str], last: Optional[str]) -> bool:
        """[first, last] 与窗口有没有交集;缺一端时按另一端判,两端都缺不算。"""
        a, b = _clock.parse_db(first), _clock.parse_db(last)
        if a is None and b is None:
            return False
        a, b = a or b, b or a
        return a <= self.end and b >= self.start


def _parse(value: Optional[str], what: str) -> Optional[_dt.datetime]:
    if value is None or str(value).strip() == "":
        return None
    at = _clock.parse_db(value)
    if at is None:
        raise WindowError("%s「%s」看不懂,请用 'YYYY-MM-DD HH:MM:SS'(数据库时间)" % (what, value))
    return at


def _hours_text(hours: float) -> str:
    return ("%d 小时" % hours) if float(hours).is_integer() else ("%.1f 小时" % hours)


def make(clk: _clock.Clock, start: Optional[str], end: Optional[str], default_hours: float,
         max_hours: Optional[int] = None, now: Optional[_dt.datetime] = None) -> Window:
    """起止补缺省(终点缺省为此刻,起点缺省为终点往前 default_hours),超过 max_hours 截成离终点最近的上限窗口。"""
    s_at, e_at = _parse(start, "起点"), _parse(end, "终点")
    notes = []
    if e_at is None:
        e_at = now if now is not None else clk.now()
    if s_at is None:
        s_at = e_at - _dt.timedelta(hours=default_hours)
        notes.append("未给起点,取终点前 %s" % _hours_text(default_hours))
    if s_at > e_at:
        raise WindowError("时间窗起点 %s 晚于终点 %s" % (_clock.text(s_at), _clock.text(e_at)))
    if max_hours is not None and e_at - s_at > _dt.timedelta(hours=max_hours):
        asked = (e_at - s_at).total_seconds() / 3600.0
        s_at = e_at - _dt.timedelta(hours=max_hours)
        notes.append("要的时间窗 %s 超过平台上限 %d 小时,已截成最近的 %d 小时(%s ~ %s)" % (
            _hours_text(asked), max_hours, max_hours, _clock.text(s_at), _clock.text(e_at)))
    return Window(s_at, e_at, ";".join(notes))
