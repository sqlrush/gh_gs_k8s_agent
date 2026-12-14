"""平台侧的时间:场景时刻 ↔ 平台各接口文档口径的时间写法,以及请求里时间参数的反向换算。

场景时刻 t(相对 T 的秒数)经 st.local(t) 得到数据库时钟(东八区**显示钟点**,naive)。显示钟点 = 真实时刻 + 显示偏移 Δ
(clock.SceneClock.display_offset,让模型看到的钟点对齐题面;--scene-clock real 时为 0)。**平台给的是真实绝对时刻**:
真实 epoch = 显示 epoch − Δ(st.display_offset)。生产里平台时间就是真实时刻,产品(common/mgmt/clock.py)按登录时测的库钟偏移
(库钟 − UTC = +8 小时 + Δ)把它换成库钟;回放要是把显示钟点当成绝对时刻,换回来就差 Δ(INS-03 冒烟里差 7 小时 45 分)。
按各接口文档的口径写出来:
  - 毫秒时间戳(告警、监控、可恢复时间段、TPOPS 慢 SQL 详情、巡检记录、实时会话、TPOPS 任务):epoch_ms
  - 带 Z 的 UTC 串 "2026-12-11T01:30:00Z"(容灾记录、操作日志):iso_z
  - 带东八区偏移的串 "2026-12-11T09:30:00+0800"(备份列表、差量备份、主机、GaussDB 任务、参数修改历史):iso_offset,
    写的是真实时刻的东八区钟点(real_local),不是显示钟点
  - "2026-12-11 01:30:00 +0000"(GaussDB 慢 SQL 详情):utc_text;"2026-12-11 09:30:00 +0800"(WDR 开关):local_tz_text
  - 带毫秒的 Z 串 "2026-12-11T01:30:00.000Z"(TopSql 的 time):iso_ms_z
反向:请求里的时间参数可能是毫秒数、带 Z / 偏移的 ISO 串、不带时区的 "yyyy-mm-dd hh:mm:ss"(平台文档写明是 UTC 的
都按 UTC 理解)、纯日期 "yyyy-mm-dd"(UTC 零点)→ 真实绝对时刻(parse_epoch)→ 加回 Δ → 场景时刻。认不出返回 None,
由投影器回平台的参数错误。
剧本帧与显示帧(挂钟写法):世界里的钟点(D0 09:30 这类时刻、备份策略窗口、按天派生的每晚备份、日志 detail 里的窗口)
一律按**剧本帧**(题面钟点 question_clock 那一套)理解,与 T-20m 这类相对写法同一个框架;显示钟点比剧本帧差一个余数
frame_shift(Δ 按 15 分钟取整剩下的那点,默认钟点下在 ±7.5 分钟以内;--scene-clock real 时可达数小时)。
  - 时刻(D0 09:30)换场景时刻时本来就按剧本帧,显示时自然平移了余数;
  - 每晚备份按剧本帧的日子与窗口起跑(day_start / clock_at / story_local),与写明的 D0 时刻同帧;
  - 给调用方看的挂钟字符串(策略窗口 start_time、日志 / 任务 detail 里的 "HH:MM-HH:MM")按余数换到显示帧,精确到分
    (向下取整:剧本帧窗口起点之后起跑的备份,换过去仍落在窗口里)—— shown_clock / shown_window / shown_detail。
  - 描述文字里的钟点不换(产品不换算文字)。剧本作者不要在 gates / reference 里写死会被余数平移的具体钟点。
"""
from __future__ import annotations

import datetime as _dt
import math
import re
from typing import Any, List, Optional

from ..clock import TZ
from ..timespec import clock_seconds

UTC = _dt.timezone.utc
_DIGITS = re.compile(r"^\s*\d{10,13}\s*$")
_ISO = re.compile(r"^\s*(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:[.,](\d{1,9}))?)?)?"
                  r"\s*(Z|z|UTC|[+-]\d{2}(?::?\d{2})?)?\s*$")


def display_offset(st) -> float:
    """显示钟点 − 真实时刻(秒);State 从场景时钟取,取不到为 0。"""
    return float(getattr(st, "display_offset", 0.0) or 0.0)


def epoch_s(st, t: float) -> float:
    """场景时刻 → 真实绝对时刻(epoch 秒)= 显示钟点(东八区)的 epoch − Δ。"""
    return st.local(t).replace(tzinfo=TZ).timestamp() - display_offset(st)


def epoch_ms(st, t: float) -> int:
    return int(math.floor(epoch_s(st, t) * 1000.0))


def scene_of_epoch(st, seconds: float) -> float:
    """真实绝对时刻(epoch 秒)→ 场景时刻:先加回 Δ 成显示钟点,再换场景时刻。"""
    return st.scene_of(_dt.datetime.fromtimestamp(seconds + display_offset(st), TZ).replace(tzinfo=None))


def real_local(st, t: float) -> _dt.datetime:
    """场景时刻的真实时刻在东八区的钟点(naive):平台写「+0800」或不带时区的本地时间串时用它。"""
    return _dt.datetime.fromtimestamp(epoch_s(st, t), TZ).replace(tzinfo=None)


def _utc(st, t: float) -> _dt.datetime:
    return _dt.datetime.fromtimestamp(epoch_s(st, t), UTC)


def iso_z(st, t: float) -> str:
    return _utc(st, t).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_ms_z(st, t: float) -> str:
    at = _utc(st, t)
    return at.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (at.microsecond // 1000)


def iso_offset(st, t: float) -> str:
    return real_local(st, t).strftime("%Y-%m-%dT%H:%M:%S+0800")


def utc_text(st, t: float) -> str:
    return _utc(st, t).strftime("%Y-%m-%d %H:%M:%S +0000")


def local_tz_text(st, t: float) -> str:
    return real_local(st, t).strftime("%Y-%m-%d %H:%M:%S +0800")


def utc_date(st, t: float) -> str:
    return _utc(st, t).strftime("%Y-%m-%d")


def parse_time(st, value: Any) -> Optional[float]:
    """请求里的时间参数 → 场景时刻;认不出返回 None。"""
    seconds = parse_epoch(value)
    return None if seconds is None else scene_of_epoch(st, seconds)


def parse_epoch(value: Any) -> Optional[float]:
    """平台时间的写法 → 真实绝对时刻(epoch 秒);认不出返回 None。13 位按毫秒、10 位按秒;不带时区的串按 UTC。
    只管写法,与场景时钟无关(一致性检查也用它解析平台响应)。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) or (isinstance(value, str) and _DIGITS.match(value)):
        number = float(value)
        seconds = number / 1000.0 if number >= 1e12 else number
        return seconds if 1e9 <= seconds < 1e10 else None
    m = _ISO.match(str(value))
    if not m:
        return None
    y, mo, d, h, mi, sec, frac, tz = m.groups()
    try:
        at = _dt.datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(sec or 0),
                          int((frac or "0")[:6].ljust(6, "0")))
    except ValueError:
        return None
    zone = _zone(tz)
    if zone is None:
        return None
    return at.replace(tzinfo=zone).timestamp()


def _zone(tz: Optional[str]) -> Optional[_dt.tzinfo]:
    if tz is None or tz.upper() in ("Z", "UTC"):
        return UTC
    m = re.match(r"^([+-])(\d{2}):?(\d{2})?$", tz)
    if not m:
        return None
    delta = _dt.timedelta(hours=int(m.group(2)), minutes=int(m.group(3) or 0))
    return _dt.timezone(delta if m.group(1) == "+" else -delta)


def grid(st, a: float, b: float, step: float) -> List[float]:
    """[a, b] 内真实绝对时刻落在 step 整数倍上的场景时刻(平台采样点对齐到整 10 秒、整分钟、整 5 分钟)。"""
    if step <= 0 or b < a:
        return []
    base = epoch_s(st, 0.0)
    k0, k1 = math.ceil((base + a) / step - 1e-9), math.floor((base + b) / step + 1e-9)
    return [k * step - base for k in range(k0, k1 + 1)]


# -- 剧本帧 ↔ 显示帧 ---------------------------------------------------------------------

DAY = 86400.0
MINUTE = 60.0
_WINDOW_TEXT = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")


def frame_shift(st) -> float:
    """显示钟点 − 剧本帧钟点(秒,规整到 ±12 小时):T 的显示钟点减题面钟点。没有题面钟点时为 0。"""
    qc = st.model.doc.question_clock
    if not qc:
        return 0.0
    shown = st.local(0.0)
    secs = shown.hour * 3600.0 + shown.minute * 60.0 + shown.second + shown.microsecond / 1e6
    return (secs - clock_seconds(qc) + DAY / 2.0) % DAY - DAY / 2.0


def story_local(st, t: float) -> _dt.datetime:
    """场景时刻在剧本帧里的钟点(naive):D0 09:30 写的就是这个钟点。"""
    return st.local(t) - _dt.timedelta(seconds=frame_shift(st))


def scene_of_story(st, at: _dt.datetime) -> float:
    return st.scene_of(at + _dt.timedelta(seconds=frame_shift(st)))


def shown_clock(st, clock: str) -> str:
    """剧本帧的 "HH:MM" → 显示帧的 "HH:MM"(加余数,向下取整到分,跨零点回绕)。"""
    h, _, m = str(clock).partition(":")
    secs = (int(h) * 3600.0 + int(m or 0) * 60.0 + frame_shift(st)) % DAY
    minutes = int(math.floor(secs / MINUTE + 1e-9)) % 1440
    return "%02d:%02d" % (minutes // 60, minutes % 60)


def shown_window(st, window: str) -> str:
    """剧本帧的 "HH:MM-HH:MM" → 显示帧(两端各加余数,向下取整到分)。"""
    a, _, b = str(window).partition("-")
    return "%s-%s" % (shown_clock(st, a), shown_clock(st, b))


def shown_detail(st, value: Any) -> Any:
    """日志 / 任务 detail:写成 "HH:MM-HH:MM" 的窗口换到显示帧,其余原样(新对象,不改入参)。"""
    if isinstance(value, str) and _WINDOW_TEXT.match(value):
        return shown_window(st, value)
    if isinstance(value, dict):
        return {k: shown_detail(st, v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [shown_detail(st, v) for v in value]
    return value


def in_window(clock_s: float, window: str) -> bool:
    """当天第 clock_s 秒是否落在 "HH:MM-HH:MM" 里(结束不含;跨零点的窗口回绕)。"""
    a, _, b = str(window).partition("-")
    lo, hi = clock_seconds(a), clock_seconds(b)
    x = clock_s % DAY
    return lo <= x < hi if lo < hi else (x >= lo or x < hi)


def day_start(st, t: float, days_back: int = 0) -> float:
    """t 所在那天(剧本帧)零点的场景时刻,往前推 days_back 天(剧本按天的事,如每晚备份;与 D0 时刻同帧)。"""
    local = story_local(st, t)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0) - _dt.timedelta(days=days_back)
    return scene_of_story(st, midnight)


def clock_at(st, day0: float, clock: str) -> float:
    """某天零点(场景时刻,day_start 给的剧本帧零点)加上剧本帧的 "HH:MM" 钟点。"""
    h, _, m = str(clock).partition(":")
    return day0 + int(h) * 3600.0 + int(m or 0) * 60.0
