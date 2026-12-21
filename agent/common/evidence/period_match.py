"""时段读数的时间吻合按「与所问窗口有重叠」判(v1.7.3 rc9,grounding._timely 用)。

**为什么要有。** 时段口径的读数(Top SQL 时段增量、WDR 快照区间、白名单带起止的取数这类)记账时 ts 取时段终点。
证据门原先只拿这个终点去比所问窗口:评估时段把所问窗口整个盖住、终点只晚了几十秒,也被判成「时间不吻合」。

**只认写明起止的时段。** 摘要里写着「年月日 时:分[:秒] – 年月日 时:分[:秒]」、且终点就是这条读数 ts 的那一段才算
(摘要里同时写着「所问 …」那一段时,按 ts 认出的是实际评估的时段,不拿所问时段充数);只有钟点、没有日期的不认。
单点读数(此刻、某一分钟)不归这里管,照旧按 ts 比。

**防误放。** 重叠按严格相交:只在端点上挨着(前一段基线恰好在窗口起点结束)不算;时段整个在窗口外的仍判不吻合;
窗口起止不是完整时刻(now、快照号、只有钟点)时这里不判,交回原来的比法。
时段长于 PERIOD_MAX_SPAN 的(一天甚至更长的累计时段)不走重叠:它和任何窗口都重叠,误放面太大,交回原来的比法。
纯函数,只用标准库与 timeline.parse_ts。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Mapping, Optional, Tuple

from ..timeline import parse_ts

_STAMP = r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?"
_RANGE = re.compile(r"(%s)\s*[–—~-]\s*(%s)" % (_STAMP, _STAMP))
PERIOD_MAX_SPAN = timedelta(hours=6)     # 时段长度上限:超过的不按重叠判(v1.7.3 rc9)


def span(item: Any) -> Optional[Tuple[datetime, datetime]]:
    """读数自己的时段起止:摘要里写明起止、终点等于这条读数 ts 的那一段;没有时为 None。"""
    end_ts = parse_ts(getattr(item, "ts", "") or "")
    if end_ts is None:
        return None
    for m in _RANGE.finditer(str(getattr(item, "summary", "") or "")):
        begin, end = parse_ts(m.group(1)), parse_ts(m.group(2))
        if begin is not None and end == end_ts and begin < end:
            return begin, end
    return None


def overlaps(item: Any, window: Mapping[str, Any]) -> bool:
    """读数时段与所问窗口严格相交时为 True;读数没有写明起止、时段长于 PERIOD_MAX_SPAN、或窗口起止不是完整时刻时为 False。"""
    got = span(item)
    if got is None or got[1] - got[0] > PERIOD_MAX_SPAN:
        return False
    low, high = parse_ts(str((window or {}).get("begin") or "")), parse_ts(str((window or {}).get("end") or ""))
    if low is None or high is None or high < low:
        return False
    return got[0] < high and low < got[1]
