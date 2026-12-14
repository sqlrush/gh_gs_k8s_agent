"""剧本里的时刻与时长写法 → 相对提问时刻 T 的秒数(float)。

时刻:
  "T"、"T-40m"、"T+5m"、"T-8h29m53s"、"T-1d2h"   相对 T 的偏移
  "D0 09:20:05"、"D-1 20:00:03"                   按题面钟点换算:D0 是 T 所在的那一天,
                                                  需要世界给出 question_clock(T 在剧本里的钟点)
  数字                                            直接是相对 T 的秒数
时长:"40m"、"1h30m"、"213s"、"500ms"、"2d"、数字(秒)。

剧本按题面钟点写时刻,世界文件照抄 D 写法最不容易抄错;回放时只用换算出来的偏移,
真实时刻 = 锚点 + 偏移,不对齐剧本里的绝对钟点。
"""
from __future__ import annotations

import re
from typing import Optional, Union

Number = Union[int, float]

_UNITS = {"d": 86400.0, "h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}
_DUR_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|d|h|m|s)")
_T_RE = re.compile(r"^T\s*(?:([+-])\s*(.+))?$")
_D_RE = re.compile(r"^D([+-]?\d+)\s+(\d{1,2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?$")


class TimeSpecError(ValueError):
    """时刻 / 时长写法认不出。世界文件是人写的,写错要当场报出来,不能静默当 0。"""


def duration(spec: Union[str, Number]) -> float:
    """时长 → 秒。"""
    if isinstance(spec, bool):
        raise TimeSpecError("时长不能是布尔值:%r" % (spec,))
    if isinstance(spec, (int, float)):
        return float(spec)
    text = str(spec).strip().replace(" ", "")
    if not text:
        raise TimeSpecError("时长为空")
    sign = -1.0 if text.startswith("-") else 1.0
    body = text.lstrip("+-")
    pos, total = 0, 0.0
    for m in _DUR_RE.finditer(body):
        if m.start() != pos:
            break
        total += float(m.group(1)) * _UNITS[m.group(2)]
        pos = m.end()
    if pos != len(body) or pos == 0:
        raise TimeSpecError("认不出的时长:%r(例:40m、1h30m、213s、500ms)" % spec)
    return sign * total


def clock_seconds(text: str) -> float:
    """"09:20:05" → 当天第几秒。"""
    m = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?$", str(text).strip())
    if not m:
        raise TimeSpecError("认不出的钟点:%r(例:09:20:05)" % text)
    h, mi, s = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    frac = float("0." + m.group(4)) if m.group(4) else 0.0
    if h > 23 or mi > 59 or s > 59:
        raise TimeSpecError("钟点越界:%r" % text)
    return h * 3600 + mi * 60 + s + frac


def at(spec: Union[str, Number, None], question_clock: Optional[str] = None) -> float:
    """时刻 → 相对 T 的秒数(负数在 T 之前)。"""
    if spec is None:
        raise TimeSpecError("时刻为空")
    if isinstance(spec, bool):
        raise TimeSpecError("时刻不能是布尔值:%r" % (spec,))
    if isinstance(spec, (int, float)):
        return float(spec)
    text = str(spec).strip()
    m = _T_RE.match(text)
    if m:
        if not m.group(1):
            return 0.0
        off = duration(m.group(2))
        return off if m.group(1) == "+" else -off
    m = _D_RE.match(text)
    if m:
        if not question_clock:
            raise TimeSpecError("用了 D 写法 %r,但世界没给 question_clock(T 在剧本里的钟点)" % text)
        day = int(m.group(1))
        sec = clock_seconds(text.split(None, 1)[1])
        return day * 86400.0 + sec - clock_seconds(question_clock)
    try:
        return duration(text)
    except TimeSpecError:
        raise TimeSpecError("认不出的时刻:%r(例:T-40m、T+5m、D-1 20:00:03、-600)" % spec) from None


def at_or_none(spec, question_clock: Optional[str] = None) -> Optional[float]:
    """可空的时刻(如「事务至今未结束」写成 null)。"""
    return None if spec is None else at(spec, question_clock)


def offset_text(seconds: float) -> str:
    """秒偏移 → "T-40m"、"T+1h2m3s" 这种写法(给参考答案占位符、报错信息用)。"""
    if abs(seconds) < 0.5:
        return "T"
    sign = "-" if seconds < 0 else "+"
    rest = int(round(abs(seconds)))
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        n, rest = divmod(rest, size)
        if n:
            parts.append("%d%s" % (n, unit))
    return "T%s%s" % (sign, "".join(parts))
