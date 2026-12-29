"""触发文字里的时点 / 时段 → 取证时段(v1.7.9)。

应用侧发现「某个时点某个指标异常」才触发巡检,话里常只有一个钟点(「14:30 左右 CPU 95%」)。首诊的换算
(triage.assessment.relative_window)只认时段和「N 分钟前」,一个钟点认不出来,巡检就按此刻取证,答的不是所问的
那一刻。这里补上:
  · 一个时点:前后各取 10 分钟(与「N 分钟前」同一口径,reltime.HALF),终点不晚于此刻;
  · 写明起止的时段、「某时到现在」:照写的取;
  · 时点就在此刻附近(NEAR 以内):不取时段,仍按此刻取证 —— 时段模式不采此刻的会话,锁链、阻塞就看不到了;
  · 说的是上线 / 发布 / 变更的时刻、一句里有几个时点、日期不成立或晚于此刻:不猜。
没写日期的按今天算,今天还没到那个钟点就是昨天;「上周五」「3 天前」这类认不出日期的不当成今天。
「昨晚 12 点」「昨晚两点」说的是后半夜,落在第二天的凌晨。now 是库所在时区的此刻(不带时区)。
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Optional, Tuple

from ..triage import reltime

NEAR = dt.timedelta(minutes=10)
_CN = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12}
_DATE = (r"(?:(?P<y>20\d\d)\s*[-/.年]\s*(?P<mo>\d{1,2})\s*[-/.月]\s*(?P<d>\d{1,2})\s*日?[\sT]*"
         r"|(?P<mo2>\d{1,2})\s*月\s*(?P<d2>\d{1,2})\s*[日号]\s*"
         r"|(?<![\d.\-/:])(?P<mo3>\d{1,2})[-/](?P<d3>\d{1,2})(?:\s+|T)|(?<!\d)(?P<d4>\d{1,2})\s*[日号]\s*"
         r"|(?P<day>大前天|昨晚|昨夜|昨天|昨日|前晚|前夜|前天|今天|今日|今早|今晚)\s*的?\s*)?")
_PERIOD = r"(?P<p>凌晨|清晨|早上|早晨|上午|中午|下午|傍晚|晚上|晚间|夜里|夜间|半夜)?\s*"
_CLOCK = (r"(?:(?<![\d.:：])(?P<h>[01]?\d|2[0-3])[:：](?P<mi>[0-5]\d)(?:[:：](?P<s>[0-5]\d))?(?![\d:：])"
          r"|(?:(?<![\d.:：])(?P<h2>[01]?\d|2[0-3])|(?P<hc>十[一二]?|[一两二三四五六七八九]))\s*点(?!\d*[个次条名位])"
          r"(?:\s*(?P<m2>[0-5]?\d)\s*分?|(?P<half>半)|整|钟)?)")
_POINT = re.compile(_DATE + _PERIOD + _CLOCK)
_JOIN = re.compile(r"\s*(?:到|至|[-~～—]+)\s*")
_NOW = re.compile(r"(?:现在|目前|此刻|当前)")
_BACK = {"昨晚": 1, "昨夜": 1, "昨天": 1, "昨日": 1, "前晚": 2, "前夜": 2, "前天": 2, "大前天": 3}
_LATE = ("昨晚", "昨夜", "前晚", "前夜", "今晚")
_NIGHT = ("晚上", "晚间", "夜里", "夜间", "半夜")
_SMALL_HOURS = 4               # 夜里几点以前算后半夜(第二天凌晨)
_OTHER_DAY = re.compile(r"上+(?:个)?(?:周|星期|礼拜|月)|(?:本|这)?(?:周|星期|礼拜)[一二三四五六日天]|(?:\d+|[一两二三四五六七八九十])\s*天前|去年")


def _date(m: "re.Match[str]", now: dt.datetime) -> Tuple[Optional[dt.date], bool]:
    """(日期, 是否写明);日期不成立时 (None, True)。没写年、没写月的,取不晚于今天的最近一个。"""
    year, month, day = m["y"], m["mo"] or m["mo2"] or m["mo3"], m["d"] or m["d2"] or m["d3"] or m["d4"]
    if day:
        today = now.date()
        try:
            at = dt.date(int(year or today.year), int(month or today.month), int(day))
            if at > today and not month:
                at = at.replace(year=at.year - (at.month == 1), month=at.month - 1 or 12)
            elif at > today and not year:
                at = at.replace(year=at.year - 1)
        except ValueError:
            return None, True
        return at, True
    if m["day"]:
        return now.date() - dt.timedelta(days=_BACK.get(m["day"], 0)), True
    return now.date(), False


def _at(m: "re.Match[str]", now: dt.datetime, base: Optional[dt.datetime] = None,
        period: str = "") -> Tuple[Optional[dt.datetime], bool]:
    """一处时点 → (时刻, 日期是否写明)。base:时段的起点,止点没写日期 / 时段词时沿用。"""
    word = m["p"] or period or ("晚上" if m["day"] in _LATE else "")
    hour = int(m["h"] or m["h2"] or _CN[m["hc"]])
    minute = int(m["mi"] or m["m2"] or (30 if m["half"] else 0))
    date, stated = _date(m, now)
    if date is None:
        return None, True
    if base is not None and not stated:
        date = base.date()
    night = word in _NIGHT or m["day"] in _LATE
    small = hour == 12 or hour <= _SMALL_HOURS
    if small and (night or word in ("凌晨", "清晨")):
        hour %= 12
    else:
        hour = reltime._hour24("晚上" if night else word or None, hour)
    at = dt.datetime.combine(date, dt.time(hour, minute, int(m["s"] or 0)))
    if night and small and (base is None or stated or base.hour >= 12):      # 起点已经在后半夜的,止点是同一天
        at += dt.timedelta(days=1)
        # 「今天半夜两点」说的是已经过去的那个凌晨;「今晚 12 点」只有过了零点才是
        if at > now and stated and (m["day"] in ("今天", "今日") and word in ("半夜", "夜里", "夜间") or now.hour <= _SMALL_HOURS):
            at -= dt.timedelta(days=1)
    return at, stated


def _span(begin: dt.datetime, end: dt.datetime) -> Tuple[str, str]:
    return begin.strftime(reltime.FMT), end.strftime(reltime.FMT)


def _explicit(text: str, first: "re.Match[str]", rest: list, now: dt.datetime) -> Tuple[str, str]:
    """「A 到 B」「A 到现在」→ 起止;不是这种写法返回 ("", "")。"""
    join = _JOIN.match(text, first.end())
    if not join:
        return "", ""
    begin, stated = _at(first, now)
    if begin is None:
        return "", ""
    if not stated and begin > now:
        begin -= dt.timedelta(days=1)
    if _NOW.match(text, join.end()) and not rest:
        return _span(begin, now) if begin < now else ("", "")
    if len(rest) != 1 or rest[0].start() > join.end():
        return "", ""
    end, end_stated = _at(rest[0], now, begin, first["p"] or ("晚上" if first["day"] in _LATE else ""))
    if end is None:
        return "", ""
    if end <= begin and not end_stated:
        end += dt.timedelta(days=1)
    return _span(begin, min(end, now)) if begin < min(end, now) else ("", "")


def window_in(text: str, now: dt.datetime) -> Tuple[str, str]:
    """触发文字 → [起, 止](库钟点);没有可用的时点返回 ("", "")。"""
    text = text or ""
    found = list(_POINT.finditer(text))
    if not found or (_OTHER_DAY.search(text) and not _date(found[0], now)[1]):
        return "", ""
    span = _explicit(text, found[0], found[1:], now)
    if span[0] or len(found) > 1:
        return span
    at, stated = _at(found[0], now)
    if at is None or reltime._change_moment(text, found[0]):
        return "", ""
    if at > now and not stated:
        at -= dt.timedelta(days=1)
    if at > now or now - at <= NEAR:
        return "", ""
    return _span(at - reltime.HALF, min(at + reltime.HALF, now))
