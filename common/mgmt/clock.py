"""管控 API 的时间 ↔ 数据库时钟(巡检镜像设计 §3.7 第 5 条:证据时间统一按数据库时钟)。

平台给的时间有三种形态,适配层一律换成数据库时钟 'YYYY-MM-DD HH:MM:SS' 再交出去:

- 毫秒时间戳(监控曲线、可恢复时间段、慢 SQL 详情):与时区无关,按 UTC 起算再加库钟偏移;
- 带时区的 ISO 串(任务、备份、操作日志):'…Z'、'…+08:00'、'…+0800'、'…+08',秒后可带小数;
- 不带时区的串('2026-12-11 09:45:12'):文档没写时区的一律按 UTC 理解(平台文档里写明了的都是 UTC),
  NAIVE_IS_UTC 写明这一假设,现场核对返回时若不符只改这一处。

反方向:巡检给的时间窗是数据库时钟,发给平台前换成毫秒时间戳 / 'YYYY-MM-DDTHH:MM:SSZ' / UTC 日期。

库钟偏移(库钟点 − UTC)复用登录建档时测好的那份(common/dbclock、common/timewin.db_offset):调用方可以直接给
timedelta、分钟数、DbClock、EnvProfile;都没有时读本次会话的档案,再没有就按本机时区,并把口径标成「本机时间」。
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import re
from typing import Any, Optional, Tuple

TEXT_FORMAT = "%Y-%m-%d %H:%M:%S"
ISO_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
LABEL_DB = "数据库时间"
LABEL_LOCAL = "本机时间"
NAIVE_IS_UTC = True
EPOCH = _dt.datetime(1970, 1, 1)
# 13 位毫秒时间戳的合理范围(2001-09 ~ 2286-11);10 位秒级只在明确是时间的字段上认(见 to_db 的 seconds 参数)
_MS_MIN, _MS_MAX = 10 ** 12, 10 ** 13
_S_MIN, _S_MAX = 10 ** 9, 10 ** 10

_ISO = re.compile(
    r"^\s*(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:[.,](\d{1,9}))?)?)?"
    r"\s*(Z|z|UTC|[+-]\d{2}(?::?\d{2})?)?\s*$")
_OFFSET_TEXT = re.compile(r"^\s*(?:UTC|GMT)?\s*([+-])(\d{1,2})(?::?(\d{2}))?\s*$", re.I)
_DIGITS = re.compile(r"^\s*-?\d+(?:\.\d+)?\s*$")
# 平台把时间包成对象时常见的键(告警的 first_alarm_time 在文档里是 Object)
_OBJECT_TIME_KEYS = ("time", "timestamp", "value", "utc_time", "occur_time", "date_time", "datetime", "ts")


@dataclasses.dataclass(frozen=True)
class Clock:
    """一次会话用的库钟:offset = 库钟点 − UTC;basis 是口径(「数据库时间」或「本机时间」)。"""

    offset: _dt.timedelta
    basis: str = LABEL_DB

    def now(self, utc: Optional[_dt.datetime] = None) -> _dt.datetime:
        base = utc if utc is not None else _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)
        return (base + self.offset).replace(microsecond=0)

    def now_text(self, utc: Optional[_dt.datetime] = None) -> str:
        return self.now(utc).strftime(TEXT_FORMAT)


# -- 偏移从哪来 ---------------------------------------------------------------------

def _local_offset() -> _dt.timedelta:
    return _dt.datetime.now().astimezone().utcoffset() or _dt.timedelta(0)


def _parse_offset_text(text: str) -> Optional[_dt.timedelta]:
    """'+08:00' / 'UTC+8' / '-0530' → timedelta;认不出返回 None。"""
    m = _OFFSET_TEXT.match(text or "")
    if not m:
        return None
    sign = -1 if m.group(1) == "-" else 1
    return sign * _dt.timedelta(hours=int(m.group(2)), minutes=int(m.group(3) or 0))


def _offset_from(db_clock: Any) -> Optional[_dt.timedelta]:
    """调用方给的各种形态 → 偏移;None 表示没给或认不出。"""
    if isinstance(db_clock, Clock):
        return db_clock.offset
    if isinstance(db_clock, _dt.timedelta):
        return db_clock
    if isinstance(db_clock, bool):
        return None
    if isinstance(db_clock, (int, float)):
        return _dt.timedelta(minutes=db_clock)
    if isinstance(db_clock, str):
        return _parse_offset_text(db_clock)
    inner = getattr(db_clock, "db_clock", None)          # EnvProfile
    target = inner if inner is not None else db_clock    # DbClock
    minutes = getattr(target, "offset_min", None)
    return _dt.timedelta(minutes=minutes) if isinstance(minutes, int) and not isinstance(minutes, bool) else None


def resolve(db_clock: Any = None) -> Clock:
    """会话用的库钟。给了就用给的;没给读本次会话的环境档案(common/dbclock);再没有按本机时区,口径标「本机时间」。"""
    if isinstance(db_clock, Clock):
        return db_clock
    offset = _offset_from(db_clock) if db_clock is not None else None
    if offset is None and db_clock is None:
        offset = _session_offset()
    if offset is None:
        return Clock(_local_offset(), LABEL_LOCAL)
    return Clock(offset, LABEL_DB)


def _session_offset() -> Optional[_dt.timedelta]:
    try:
        from .. import dbclock
        return dbclock.offset_for(None)
    except Exception:                       # noqa: BLE001 —— 档案读不到(未登录、单测):退回本机时区,不影响取数
        return None


# -- 平台 → 库钟 --------------------------------------------------------------------

def ms_to_db(ms: Any, clock: Clock) -> Optional[str]:
    """毫秒时间戳 → 库钟文本;不是合理的毫秒数返回 None。"""
    try:
        value = float(ms)
    except (TypeError, ValueError):
        return None
    if not _MS_MIN <= abs(value) < _MS_MAX:
        return None
    return (EPOCH + _dt.timedelta(milliseconds=value) + clock.offset).strftime(TEXT_FORMAT)


def iso_to_db(text: Any, clock: Clock, naive_utc: bool = NAIVE_IS_UTC) -> Optional[str]:
    """ISO / 'YYYY-MM-DD HH:MM:SS' 串 → 库钟文本。带时区按时区换;不带时区按 naive_utc(默认当 UTC);
    naive_utc=False 表示这串本来就是库钟点(原样规整)。认不出返回 None。"""
    m = _ISO.match(str(text or ""))
    if not m:
        return None
    y, mo, d, h, mi, sec, _frac, tz = m.groups()
    try:
        at = _dt.datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(sec or 0))
    except ValueError:
        return None
    if tz is None:
        return (at + clock.offset if naive_utc else at).strftime(TEXT_FORMAT)
    zone = _dt.timedelta(0) if tz.upper() in ("Z", "UTC") else _parse_offset_text(tz)
    if zone is None:
        return None
    return (at - zone + clock.offset).strftime(TEXT_FORMAT)


def to_db(value: Any, clock: Clock, seconds: bool = False, naive_utc: bool = NAIVE_IS_UTC) -> Optional[str]:
    """任意形态的平台时间 → 库钟文本;认不出返回 None(调用方据此判「时间缺失」,不猜)。

    数字 / 纯数字串按 13 位毫秒认;seconds=True 时 10 位秒级也认(只在文档写明是秒的字段上开)。
    对象按常见键(time、timestamp、value …)取里面那个值再认。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, dict):
        inner = next((value[k] for k in _OBJECT_TIME_KEYS if value.get(k) not in (None, "")), None)
        if inner is None and len(value) == 1:
            inner = next(iter(value.values()))
        return to_db(inner, clock, seconds, naive_utc) if not isinstance(inner, dict) else None
    if isinstance(value, (int, float)) or (isinstance(value, str) and _DIGITS.match(value)):
        number = float(value)
        if seconds and _S_MIN <= abs(number) < _S_MAX:
            number *= 1000
        return ms_to_db(number, clock)
    return iso_to_db(value, clock, naive_utc)


def to_ms(value: Any) -> Optional[float]:
    """平台时间 → 精确的 epoch 毫秒(算耗时用:库钟文本只到秒,1.16 秒的语句会被算成 1 秒或 2 秒)。
    数字 / 纯数字串按 13 位毫秒;ISO 串带小数秒也认,不带时区按 UTC(两端同一写法时差值不受影响)。认不出返回 None。"""
    if value is None or isinstance(value, (bool, dict)):
        return None
    if isinstance(value, (int, float)) or (isinstance(value, str) and _DIGITS.match(value)):
        number = float(value)
        return number if _MS_MIN <= abs(number) < _MS_MAX else None
    m = _ISO.match(str(value))
    if not m:
        return None
    y, mo, d, h, mi, sec, frac, tz = m.groups()
    try:
        at = _dt.datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(sec or 0))
    except ValueError:
        return None
    zone = _dt.timedelta(0) if tz is None or tz.upper() in ("Z", "UTC") else _parse_offset_text(tz)
    if zone is None:
        return None
    return (at - zone - EPOCH).total_seconds() * 1000 + int((frac or "0")[:6].ljust(6, "0")) / 1000.0


def looks_absolute(value: Any) -> bool:
    """这个值像不像一个绝对时刻(13 位毫秒数或 ISO 串)。通用扁平化只换「像时刻」的值:耗时字段(db_time=360.06)不能动。"""
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float)):
        return _MS_MIN <= abs(value) < _MS_MAX
    if isinstance(value, str):
        return bool(_ISO.match(value)) or (bool(re.match(r"^\s*\d{13}\s*$", value)))
    return isinstance(value, dict) and any(k in value for k in _OBJECT_TIME_KEYS)


# -- 库钟 → 平台 --------------------------------------------------------------------

def parse_db(text: Any) -> Optional[_dt.datetime]:
    """库钟文本('YYYY-MM-DD HH:MM[:SS]',日期与时刻之间可用 T)→ datetime;认不出返回 None。"""
    m = _ISO.match(str(text or ""))
    if not m or m.group(8) is not None or m.group(4) is None:
        return None
    y, mo, d, h, mi, sec = (int(x or 0) for x in m.groups()[:6])
    try:
        return _dt.datetime(y, mo, d, h, mi, sec)
    except ValueError:
        return None


def db_to_ms(at: _dt.datetime, clock: Clock) -> int:
    """库钟点 → 13 位毫秒时间戳。"""
    return int(round((at - clock.offset - EPOCH).total_seconds() * 1000))


def db_to_iso_utc(at: _dt.datetime, clock: Clock) -> str:
    """库钟点 → 'YYYY-MM-DDTHH:MM:SSZ'(任务、备份、操作日志、TopSQL 的时间参数)。"""
    return (at - clock.offset).strftime(ISO_UTC_FORMAT)


def db_to_utc_date(at: _dt.datetime, clock: Clock) -> str:
    """库钟点 → 该时刻的 UTC 日期 'YYYY-MM-DD'(可恢复时间段按 UTC 日期查)。"""
    return (at - clock.offset).strftime("%Y-%m-%d")


def utc_dates(start: _dt.datetime, end: _dt.datetime, clock: Clock, limit: int) -> Tuple[str, ...]:
    """库钟时间窗覆盖到的 UTC 日期(从近到远,最多 limit 天)。"""
    first, last = (start - clock.offset).date(), (end - clock.offset).date()
    days = []
    day = last
    while day >= first and len(days) < limit:
        days.append(day.strftime("%Y-%m-%d"))
        day -= _dt.timedelta(days=1)
    return tuple(days)


def text(at: _dt.datetime) -> str:
    return at.strftime(TEXT_FORMAT)
