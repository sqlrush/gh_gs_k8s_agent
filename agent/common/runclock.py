"""正在执行的语句「已运行多久」:数据库此刻时间 − pg_stat_activity.query_start(gaussdb-explain / gaussdb-sqltune 共用,1.6.2)。

「此刻」取数据库的钟点,不取本机时钟:被测机与数据库的时钟可以不一致(时钟偏差;回放环境里库里的钟点还会整体平移到
题面时刻),拿本机时钟去减会差出几小时。数据库此刻时间优先按登录建档时测得的库钟点偏移推算(common/dbclock,
不新增调用);档案里没有偏移时,再取已登记的只读脚本 health.live_counters 的 now 项(common/windata.py 取库钟点
用的同一条)。都不新增、不修改白名单 SQL。

两边都带时区偏移时按绝对时刻相减;库钟点那条是 to_char(now()) 的无时区文本时,与 query_start 一样按会话时区的
墙上时间相减(两者都按实例的 TimeZone 输出)。取不到、认不出,或得出负数时不给时长,只说明原因,不猜。
(原在 gaussdb-explain/scripts/runsession.py,sqltune 也要算「此刻这一次跑了多久」,挪到这里共用。)
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import datetime as _dt
import re
from typing import Optional

from common import access, dbclock, timeline
from common.windata import CLOCK_SCRIPT

RUNNING_NOTE = "按数据库此刻时间(now())− query_start 计算"
_UNITS = ((86400, "天"), (3600, "小时"), (60, "分"), (1, "秒"))
_WALL = re.compile(r"^(\d{4})[-/](\d{2})[-/](\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?")
_OFFSET = re.compile(r"(?:[+-]\d{2}(?::?\d{2})?|[Zz])$")
_DB_TEXT = "%Y-%m-%d %H:%M:%S"
# 库此刻只到整秒(偏移推算的去掉了微秒),query_start 带微秒:刚开始的语句会得出零点几秒的负数。这么点以内按 0 秒,
# 再多就是两个时刻对不上,不给时长
CLOCK_SLACK_S = 2.0


def instance_of(conn_name: str = ""):
    """取数的那台:给了连接名就解析成 Connection(dbclock 按它找环境档案);没给 = 本次会话那台(None)。"""
    if not conn_name:
        return None
    try:
        from common import config
        return config.resolve(conn_name)
    except Exception:  # noqa: BLE001 —— 解析不了就按本次会话那台找档案,再不行退回查库
        return None


def profile_now(instance=None) -> str:
    """按环境档案里的库钟点偏移推算的数据库此刻(墙上时间文本);档案里没有偏移时返回空串。"""
    try:
        at, basis = dbclock.db_now(instance)
    except Exception:  # noqa: BLE001 —— 档案读不了就退回查库
        return ""
    return at.strftime(_DB_TEXT) if basis == dbclock.LABEL_DB else ""


def db_now(runner, instance=None) -> str:
    """数据库此刻的钟点文本:先按档案里的库钟点偏移(不调用);没有偏移再取 health.live_counters 的 now 项;
    脚本失败或没有这一项时返回空串。"""
    text = profile_now(instance)
    if text:
        return text
    try:
        rows = runner.run(CLOCK_SCRIPT, {})
    except (access.QueryError, access.AccessError):
        return ""
    for row in rows or []:
        if isinstance(row, dict) and row.get("item") == "now":
            return str(row.get("value") or "").strip()
    return ""


def _wall(text: str) -> Optional[_dt.datetime]:
    m = _WALL.match(text.strip())
    if not m:
        return None
    y, mo, d, h, mi, s, frac = m.groups()
    try:
        return _dt.datetime(int(y), int(mo), int(d), int(h), int(mi), int(s), int((frac or "0")[:6].ljust(6, "0")))
    except ValueError:
        return None


def elapsed_seconds(query_start: str, now_text: str) -> Optional[int]:
    """query_start 到数据库此刻的整秒数;任一取不到 / 认不出,或得出负数时为 None。"""
    qs, now = str(query_start or "").strip(), str(now_text or "").strip()
    if not qs or not now:
        return None
    if _OFFSET.search(qs) and _OFFSET.search(now):
        start, end = timeline.parse_ts(qs), timeline.parse_ts(now)
    else:                                   # 至少一边没有时区:按同一会话时区的墙上时间相减
        start, end = _wall(qs), _wall(now)
    if start is None or end is None:
        return None
    secs = (end - start).total_seconds()
    if -CLOCK_SLACK_S < secs < 0:
        return 0
    return int(secs) if secs >= 0 else None


def span_text(seconds: int) -> str:
    """整秒数写成「1 小时 2 分 5 秒」,为零的单位不写;0 写「0 秒」。"""
    rest, parts = max(0, int(seconds)), []
    for size, unit in _UNITS:
        n, rest = divmod(rest, size)
        if n:
            parts.append(f"{n} {unit}")
    return " ".join(parts) or "0 秒"


__all__ = ["CLOCK_SCRIPT", "RUNNING_NOTE", "db_now", "elapsed_seconds", "instance_of", "profile_now", "span_text"]
