"""白名单取数用到的时刻:一律按数据库的钟点(common/dbclock;登录时测过库钟偏移,取不到才退回本机时间并标明口径)。

为什么:容器常是 UTC、库在本地时区。模型拿容器 `date` 算时间窗参数,窗口会整体偏几个小时(w3 实测差 8 小时),
取数时刻写本机钟点也会与同一轮其他技能的「数据库时间」对不上。所以 search / show / run 在条目带时间参数时给出
「库当前时刻」,run 的取数时刻、申请的时间也按库钟点写。
"""
from __future__ import annotations

import time
from typing import Any, Dict, Iterable, Tuple

from .. import dbclock

TEXT_FORMAT = "%Y-%m-%d %H:%M:%S"
TIME_TYPES = ("DATETIME", "TIMESTAMP")


def now(conn: Any = None) -> Tuple[str, str]:
    """(库此刻 'YYYY-MM-DD HH:MM:SS', 口径「数据库时间」/「本机时间」)。"""
    try:
        at, basis = dbclock.db_now(conn)
    except Exception:  # noqa: BLE001 —— 档案读不了时退回本机时间,不挡取数
        return time.strftime(TEXT_FORMAT), dbclock.LABEL_LOCAL
    return at.strftime(TEXT_FORMAT), basis


def db_now_info(conn: Any = None) -> Dict[str, Any]:
    """给模型看的库当前时刻:DateTime 参数按 now 写;Timestamp 参数(Unix 时间戳)与时区无关,按 epoch_ms。"""
    text, basis = now(conn)
    return {"now": text, "basis": basis, "epoch_ms": int(time.time() * 1000)}


def has_time_params(params: Iterable[Any]) -> bool:
    return any(str(getattr(p, "type", "") or "").upper() in TIME_TYPES for p in params)


def note(info: Dict[str, Any]) -> str:
    return ("库当前时刻：%s（%s；Unix 毫秒时间戳 %d）。时间窗参数按库时刻算，不要用容器的 date"
            % (info["now"], info["basis"], info["epoch_ms"]))
