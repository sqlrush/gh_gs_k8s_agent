"""单次类指标(每次执行的平均耗时、平均 CPU 这类)在两个时段的前后对比(v1.7.3 rc9,readings.moment_lines 用)。

**为什么要有。** 同一语句在两个不重叠的时段各取一次平均耗时(前一日同一时段、本时段这类),回答该写成并列对比
「前一时段 x ms → 后一时段 y ms，约 n 倍」。素材原先把它当「同一读数在不同时刻各取一次」,要求各写各的时刻、
不拼成一句,写作者就把两个读数拆在两处写,前后对比读不出来。

**只认这几种。** 指标名像单次类(avg / mean 单独成段、per_call / per_exec、平均、每次、单次);恰好两条,
都写明起止(period_match.span)、两段不重叠(端点挨着不算重叠);两个读数都是正数。倍数由代码算,保留 1 位小数,
不足 0.1 倍的不给。累计计数、总量(随时段长短变,不能直接比)不归这里管,由调用方先排除,照原来的口径写。
纯函数,只用标准库。
"""
from __future__ import annotations

import re
from typing import Any, Optional, Sequence, Tuple

from . import period_match

_PER_RUN = re.compile(r"(?:^|_)(?:avg|mean)(?:_|$)|per_?(?:call|exec|execution|run)(?:_|$)|平均|每次|单次", re.I)
_UNIT = re.compile(r"(?:_|\(|（)(ms|us|s|sec|毫秒|微秒|秒)[)）]?$", re.I)
_UNIT_NAMES = {"ms": "ms", "毫秒": "ms", "us": "us", "微秒": "us", "s": "s", "sec": "s", "秒": "s"}
_NUM = re.compile(r"^\d+(?:\.\d+)?$")
MIN_RATIO = 0.1          # 倍数保留 1 位小数,小于这个就写不出有意义的倍数


def is_per_run(item: Any) -> bool:
    """指标名像单次类(每次执行的平均值)。"""
    return bool(_PER_RUN.search(str(getattr(item, "metric", "") or "")))


def number(item: Any) -> Optional[float]:
    """读数是正数时返回数值;不是数、是布尔值或不大于 0 时为 None。"""
    value = getattr(item, "value", None)
    text = str(value).strip()
    if isinstance(value, bool) or not _NUM.match(text):
        return None
    found = float(text)
    return found if found > 0 else None


def shown(item: Any) -> str:
    """读数原文,指标名带时间单位(_ms、(毫秒) 这类)时补上单位。"""
    m = _UNIT.search(str(getattr(item, "metric", "") or ""))
    text = str(getattr(item, "value", "")).strip()
    return "%s %s" % (text, _UNIT_NAMES[m.group(1).lower()]) if m else text


def ratio(early: Any, late: Any) -> str:
    """后一时段是前一时段的几倍,保留 1 位小数。"""
    return "%.1f" % (number(late) / number(early))


def pair(rows: Sequence[Any]) -> Optional[Tuple[Any, Any]]:
    """恰好两条单次类读数、各自写明起止、两段不重叠、读数都是正数、倍数不小于 MIN_RATIO:按时段先后返回;否则 None。"""
    if len(rows) != 2 or not all(is_per_run(it) and number(it) is not None for it in rows):
        return None
    spans = [period_match.span(it) for it in rows]
    if None in spans:
        return None
    (begin_a, end_a), (begin_b, end_b) = spans
    if begin_a < end_b and begin_b < end_a:
        return None
    early, late = (rows[0], rows[1]) if begin_a < begin_b else (rows[1], rows[0])
    return (early, late) if number(late) / number(early) >= MIN_RATIO else None
