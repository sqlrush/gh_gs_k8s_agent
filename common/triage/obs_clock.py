"""首诊证据的采集时刻按库钟点写。

容器时钟(常是 UTC)与数据库所在时区不同时,按容器钟写的「采集时间」对不上库里会话、快照的时刻,
模型拿它去比时段就会算错。环境档案里记了库钟偏移(common/dbclock:登录建档时测的库钟点 − 本机 UTC)时,
采集时刻 = 本机 UTC + 偏移,写成不带时区的「YYYY-MM-DD HH:MM:SS」,与快照、技能输出的库内时刻同一口径;
档案里没有偏移(没登录、旧档案)时沿用原来的东八区写法,不报错。

**拿库钟点的时刻串与真实时刻比(v1.6.2)。** timeline.parse_ts 把不带时区的串按东八区解析;库钟点与东八区墙钟不一致时
(库在别的时区、库钟与本机钟错开),直接与首诊开始的真实时刻(epoch)比会差出整段偏移 —— 库钟落后时,刚采的证据
全被当成「首诊开始前的旧记录」。naive_shift_s 给出真实时刻要加的秒数(库钟偏移 − 东八区偏移);带时区的串、
档案里没有偏移时为 0,与原来相同。db_ts 把带时区的时刻(如建档时刻)换成库钟点写法,台账里同一口径。
"""
from __future__ import annotations

import datetime as _dt
import re
from typing import Any, Optional

from .. import dbclock
from .. import timeline as tl

DB_TIME_LABEL = dbclock.LABEL_DB
_NAIVE_TS = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}(:\d{2})?$")
_AWARE_TS = re.compile(r"(?:[Zz]|[+-]\d{2}:?\d{2})$")


def observed_ts(instance: Any = None, *, utc: Optional[_dt.datetime] = None) -> str:
    """此刻的采集时刻。instance 同 dbclock.db_now(档案、连接、档案键;None = 本次会话那台)。"""
    now, basis = dbclock.db_now(instance, utc=utc)
    if basis == dbclock.LABEL_DB:
        return now.strftime(dbclock.TEXT_FORMAT)
    return tl.format_ts(_dt.datetime.now(tl.TZ_SHANGHAI))


def file_stamp(instance: Any = None, *, utc: Optional[_dt.datetime] = None) -> str:
    """首诊台账 / 明细文件名里的时间戳(YYYYMMDD-HHMMSS):与采集时刻同一口径,有库钟偏移按库钟点,否则东八区。"""
    now, basis = dbclock.db_now(instance, utc=utc)
    if basis != dbclock.LABEL_DB:
        now = _dt.datetime.now(tl.TZ_SHANGHAI)
    return now.strftime(dbclock.FILE_FORMAT)


def is_db_time(ts: Any) -> bool:
    """不带时区的时刻串:按库钟点写的采集时刻,以及快照、技能输出里的库内时刻。带时区后缀的是本机钟。"""
    return bool(_NAIVE_TS.match(str(ts or "").strip()))


def naive_shift_s(ts: Any, instance: Any = None) -> float:
    """不带时区的时刻串(库钟点)按东八区解析后,要与真实时刻(epoch)比,真实时刻需加的秒数:库钟偏移 − 东八区偏移。
    带时区的串、空串、档案里没有偏移时为 0。instance 同 dbclock.db_now(档案、连接、档案键;None = 本次会话那台)。"""
    text = str(ts or "").strip()
    if not text or _AWARE_TS.search(text):
        return 0.0
    offset = dbclock.offset_for(instance)
    if offset is None:
        return 0.0
    return (offset - (tl.TZ_SHANGHAI.utcoffset(None) or _dt.timedelta(0))).total_seconds()


def db_ts(ts: Any, instance: Any = None) -> str:
    """带时区的时刻串(本机钟写法,如建档时刻)→ 库钟点「YYYY-MM-DD HH:MM:SS」。不带时区的、解析不了的、
    档案里没有偏移时原样返回。"""
    text = str(ts or "").strip()
    if not text or not _AWARE_TS.search(text):
        return text
    offset = dbclock.offset_for(instance)
    at = tl.parse_ts(text)
    if offset is None or at is None:
        return text
    return (at.astimezone(_dt.timezone.utc).replace(tzinfo=None) + offset).strftime(dbclock.TEXT_FORMAT)
