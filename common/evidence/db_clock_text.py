"""给用户看的时点按数据库时钟写(v1.7.7 P4c)。

台账里不带时区的时刻串本来就是库钟点(obs_clock 的口径)。带时区后缀的是容器本机钟(环境档案建档时刻、
调优记进台账的计划采集时刻等):容器与库钟可能差出整段(见过差 14 小时多的),照写进素材,
模型会把两种钟点写进同一句。这里统一:
  · to_db:能用档案里的库钟偏移换算就换成「YYYY-MM-DD HH:MM:SS」库钟点;换不了如实告诉调用方;
  · detail:台账明细里的「采集时间」一项。换算后标「数据库时间」;换不了标「容器钟，正文不写」(容器本机钟,正文不照写)。
instance 同 common/dbclock.profile_for(档案、档案键);空串不查档案,只认不带时区的串。
"""
from __future__ import annotations

import re
from typing import Any, Tuple

from .. import dbclock
from ..triage import obs_clock

CONTAINER_LABEL = "容器钟，正文不写"     # 每行都带:写短,素材有输出上限(waiter_digest.STDOUT_BUDGET_BYTES)
_AWARE = re.compile(r"(?:[Zz]|[+-]\d{2}:?\d{2})$")


def to_db(ts: Any, instance: Any = "") -> Tuple[str, bool]:
    """(时刻串, 是否库钟点)。不带时区的原样算库钟点;带时区的按库钟偏移换算,换不了原样返回并标 False。"""
    text = str(ts or "").strip()
    if not text:
        return "", False
    if not _AWARE.search(text):
        return text, True
    if isinstance(instance, str) and not instance.strip():
        return text, False
    converted = obs_clock.db_ts(text, instance)
    return converted, converted != text and obs_clock.is_db_time(converted)


def detail(ts: Any, instance: Any = "") -> str:
    """台账明细里的采集时间一项。"""
    text, on_db = to_db(ts, instance)
    if on_db and obs_clock.is_db_time(text):
        return "采集时间（%s）=%s" % (dbclock.LABEL_DB, text)
    if _AWARE.search(text):
        return "采集时间（%s）=%s" % (CONTAINER_LABEL, text)
    return "采集时间=%s" % text
