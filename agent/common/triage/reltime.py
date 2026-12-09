"""题述里相对此刻的说法 → 所问时段(数据库所在时区)。

「大约 N 小时 M 分钟前」「N 分钟前」「半小时前」「一个多小时前」:以那一刻为中心前后各取 10 分钟
(只说到「多少个多小时」的前后各 30 分钟),终点不晚于此刻。说的是还在持续的现象(「现在还慢」「N 分钟前开始变慢」
且没说已恢复)时不取时段 —— 那是问此刻,时段模式会跳过此刻的会话采样。同一句里有两处相对说法时不猜。
命令行的 --begin-time/--end-time 也可写 85m-ago 这类相对写法(和 health --from 同一套,common.timewin.parse_time)。
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Optional, Tuple

from .. import timeline as tl
from .. import timewin

HALF = dt.timedelta(minutes=10)
WIDE_HALF = dt.timedelta(minutes=30)
FMT = "%Y-%m-%d %H:%M:%S"
_CN = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_AGO = re.compile(
    r"(?:(\d+|[一二两三四五六七八九十])\s*个?\s*(多)?\s*小时\s*(?:(\d+)\s*分(?:钟)?)?"
    r"|(半)\s*个?\s*小时|(\d+)\s*分钟)\s*(?:之|以)?前"
)
_ONGOING = re.compile(r"一直到现在|至今仍|目前仍|现在(?:仍|还|依然)|直到现在|此刻仍|仍在")
_STARTED = re.compile(r"^\s*(?:就)?开始")
_RECOVERED = re.compile(r"好了|恢复|消失|结束|过去了|停了")


def _minutes(m: "re.Match[str]") -> Tuple[int, bool]:
    hours, more, mins, half, only_mins = m.groups()
    if half:
        return 30, False
    if only_mins:
        return int(only_mins), False
    h = int(hours) if hours.isdigit() else _CN[hours]
    return h * 60 + int(mins or 0), bool(more and not mins)


def ago_window(query: str, now: dt.datetime) -> Tuple[str, str]:
    """now 是数据库所在时区的此刻(不带时区)。认不出、说不准就返回 ("", "")。"""
    text = query or ""
    found = list(_AGO.finditer(text))
    if len(found) != 1 or _ONGOING.search(text):
        return "", ""
    m = found[0]
    if _STARTED.match(text[m.end():]) and not _RECOVERED.search(text):
        return "", ""
    minutes, wide = _minutes(m)
    if minutes <= 0:
        return "", ""
    center = now - dt.timedelta(minutes=minutes)
    half = WIDE_HALF if wide else HALF
    begin, end = center - half, min(center + half, now)
    return (begin.strftime(FMT), end.strftime(FMT)) if begin < end else ("", "")


def local_now(db_timezone: str, now: Optional[dt.datetime] = None) -> dt.datetime:
    zone = tl.resolve_tz(db_timezone)
    return (now or dt.datetime.now(zone)).astimezone(zone).replace(tzinfo=None, microsecond=0)


def absolute_times(begin: str, end: str, db_timezone: str,
                   now: Optional[dt.datetime] = None) -> Tuple[str, str]:
    """--begin-time/--end-time 里的 85m-ago、now 换成数据库所在时区的绝对时间;其余写法原样返回。写错抛 ValueError。"""
    def one(text: str, what: str) -> str:
        raw = (text or "").strip()
        if raw.lower() == "now":
            return local_now(db_timezone, now).strftime(FMT)
        if not raw.lower().endswith("-ago"):
            return text or ""
        return timewin.parse_time(raw, what, local_now(db_timezone, now)).strftime(FMT)
    return one(begin, "--begin-time"), one(end, "--end-time")
