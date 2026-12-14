"""库钟点的统一来源:报告里的「检查于 / 检查时间 / 采集时间」、台账文件名都按数据库的钟点写。

**为什么要有:** 这些时刻原先取容器本机时间。容器与数据库可能不在同一时区(现场常见:容器 UTC、库在东八区),
模型拿「检查于 15:40」去对库里 23:40 的会话、快照,就会把时段算错。

**怎么测:** 登录建档时 env.version_probe 已经取到库的 db_now(clock_timestamp());与当时的本机 UTC 相减,
按 15 分钟取整(timewin.db_offset,时区偏移都是 15 分钟的整数倍,取整也吸收了取数延迟与本机钟的小偏差),
连同测量时刻记进环境档案(EnvProfile.db_clock)。不新增中间件调用。复用缓存的登录在偏移超过 MAX_AGE 没测时
随指纹一起重测(collector),以跟上夏令时切换、库时区参数调整。

**怎么用:**
    from common import dbclock
    now, basis = dbclock.db_now()            # 本次会话那台实例的库钟点;basis 是「数据库时间」或「本机时间」
    now, basis = dbclock.db_now(conn)        # 指定连接(Connection)、档案键(str)或档案(EnvProfile)也行
    dbclock.now_text()                       # 'YYYY-MM-DD HH:MM:SS（数据库时间）'
    dbclock.file_stamp()                     # 'YYYYMMDD-HHMMSS',按库钟点,给台账等文件名用

档案里没有偏移(未登录、旧档案、建档时没取到 db_now)时退回本机时间,口径写「本机时间」,**不报错**。
"""
from __future__ import annotations

import datetime as _dt
from typing import Any, Optional, Tuple

from . import timewin
from .env_profile.schema import DbClock

LABEL_DB = "数据库时间"
LABEL_LOCAL = "本机时间"
MAX_AGE = _dt.timedelta(hours=24)
TEXT_FORMAT = "%Y-%m-%d %H:%M:%S"
FILE_FORMAT = "%Y%m%d-%H%M%S"
_DB_FORMAT = "%Y-%m-%d %H:%M:%S"
_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def utc_now() -> _dt.datetime:
    """本机此刻的 UTC(不带时区的 datetime)。"""
    return _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)


def measure(db_now_text: Any, utc: Optional[_dt.datetime] = None) -> DbClock:
    """库的 db_now 文本('YYYY-MM-DD HH:MM:SS',可带小数秒)+ 同一时刻的本机 UTC → DbClock。

    解析不了时偏移为 None,但仍记下这次尝试的时刻(needs_refresh 据此不在 MAX_AGE 内反复重测)。
    """
    at = utc or utc_now()
    stamp = at.strftime(_UTC_FORMAT)
    try:
        db_now = _dt.datetime.strptime(str(db_now_text or "").strip()[:19], _DB_FORMAT)
    except ValueError:
        return DbClock(offset_min=None, measured_utc=stamp)
    offset = timewin.db_offset(db_now, at)
    return DbClock(offset_min=int(offset.total_seconds() // 60), measured_utc=stamp)


def offset_of(clock: Optional[DbClock]) -> Optional[_dt.timedelta]:
    if clock is None or clock.offset_min is None:
        return None
    return _dt.timedelta(minutes=clock.offset_min)


def measured_at(clock: Optional[DbClock]) -> Optional[_dt.datetime]:
    try:
        return _dt.datetime.strptime(str(getattr(clock, "measured_utc", "") or ""), _UTC_FORMAT)
    except ValueError:
        return None


def needs_refresh(clock: Optional[DbClock], utc: Optional[_dt.datetime] = None) -> bool:
    """从没测过(旧档案)或上次测量 / 尝试已超过 MAX_AGE 时要重测。"""
    at = measured_at(clock)
    return at is None or (utc or utc_now()) - at > MAX_AGE


def _session_profile() -> Any:
    from . import config
    from .env_profile import store
    try:
        conn = config.resolve(None)   # 本次会话那台(显式传 None,与各技能里 resolve(args.conn) 同一调用形状)
    except (config.ConfigError, OSError, ValueError):
        return None
    return store.load_profile(store.instance_key_for(conn))


def profile_for(instance: Any = None) -> Any:
    """instance:None = 本次会话那台;EnvProfile;Connection;档案键(str)。读不到返回 None,不抛。"""
    from .env_profile import store
    if instance is None:
        return _session_profile()
    if hasattr(instance, "db_clock"):
        return instance
    if isinstance(instance, str):
        return store.load_profile(instance) if instance.strip() else None
    try:
        return store.load_profile(store.instance_key_for(instance))
    except (AttributeError, TypeError, ValueError):
        return None


def offset_for(instance: Any = None) -> Optional[_dt.timedelta]:
    """实例档案里记下的库钟偏移(库钟点 − 本机 UTC,含库所在时区);没登录、旧档案、没测到时 None。"""
    return offset_of(getattr(profile_for(instance), "db_clock", None))


def db_now(instance: Any = None, *, utc: Optional[_dt.datetime] = None) -> Tuple[_dt.datetime, str]:
    """(库此刻的本地钟点, 口径)。档案里有偏移:本机 UTC + 偏移,口径「数据库时间」;否则本机时间,口径「本机时间」。"""
    offset = offset_for(instance)
    if offset is None:
        return _dt.datetime.now().replace(microsecond=0), LABEL_LOCAL
    return ((utc or utc_now()) + offset).replace(microsecond=0), LABEL_DB


def now_text(instance: Any = None, fmt: str = TEXT_FORMAT) -> str:
    """'YYYY-MM-DD HH:MM:SS（数据库时间）';退回本机时间时括号里写「本机时间」。"""
    at, basis = db_now(instance)
    return "%s（%s）" % (at.strftime(fmt), basis)


def file_stamp(instance: Any = None, fmt: str = FILE_FORMAT) -> str:
    """按库钟点的文件名时间戳(不带口径);退回本机时间时同样格式。"""
    return db_now(instance)[0].strftime(fmt)


__all__ = [
    "FILE_FORMAT", "LABEL_DB", "LABEL_LOCAL", "MAX_AGE", "TEXT_FORMAT", "db_now", "file_stamp", "measure",
    "measured_at", "needs_refresh", "now_text", "offset_for", "offset_of", "profile_for", "utc_now",
]
