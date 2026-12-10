"""--pid 输出里的会话时间:当前语句的开始时刻(pg_stat_activity.query_start)与已运行时长。

query_start 来自 explain.py 已经调用的 explain.session_by_pid(白名单脚本本来就取它),不新增 SQL。
已运行时长 = 数据库此刻时间 − query_start。「此刻」取数据库的钟点,不取本机时钟:被测机与数据库的时钟可以不一致
(时钟偏差;回放环境里库里的钟点还会整体平移到题面时刻),拿本机时钟去减会差出几小时。数据库此刻时间优先按登录建档时
测得的库钟点偏移推算(common/dbclock,不新增调用);档案里没有偏移时,再取已登记的只读脚本 health.live_counters 的
now 项(common/windata.py 取库钟点用的同一条)。都不新增、不修改白名单 SQL。

两边都带时区偏移时按绝对时刻相减;库钟点那条是 to_char(now()) 的无时区文本时,与 query_start 一样按会话时区的
墙上时间相减(两者都按实例的 TimeZone 输出)。取不到、认不出,或得出负数时不给时长,只说明原因,不猜。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from typing import Any, Dict

# 取库钟点、算已运行时长的几步挪到了 common/runclock.py(sqltune 也用);这里按原名导回,explain.py 与单测照旧按
# runsession.<名字> 调用
from common.runclock import (  # noqa: F401
    CLOCK_SCRIPT, RUNNING_NOTE, db_now, elapsed_seconds, instance_of, profile_now, span_text,
)


def fields(pid: int, query_start: Any, now_text: str) -> Dict[str, Any]:
    """json 输出的 session 块:pid、query_start 原样、数据库此刻、已运行秒数与写法(取不到时为 None / 空串)。"""
    qs = str(query_start or "").strip()
    secs = elapsed_seconds(qs, now_text)
    return dict(pid=pid, query_start=qs, db_now=str(now_text or "").strip(), running_seconds=secs,
                running_text=span_text(secs) if secs is not None else "", running_note=RUNNING_NOTE)


def markdown_line(info: Dict[str, Any]) -> str:
    """报告「执行计划」里的一行会话时间说明(引用块)。"""
    pid, qs, secs = info.get("pid"), info.get("query_start", ""), info.get("running_seconds")
    if not qs:
        return (f"> 会话:pid={pid};pg_stat_activity 里没有取到该会话的 query_start"
                f"(会话已结束或当前没有语句),无法计算运行时长。")
    if secs is None:
        why = "数据库此刻时间没取到" if not info.get("db_now") else "时间格式认不出或两者先后不符"
        return f"> 会话:pid={pid},当前语句开始于 {qs}(query_start);{why},运行时长无法计算。"
    return (f"> 会话:pid={pid},当前语句开始于 {qs}(query_start),已运行 {info.get('running_text')}"
            f"(约 {secs} 秒,{RUNNING_NOTE})。")


__all__ = ["RUNNING_NOTE", "db_now", "profile_now", "instance_of", "elapsed_seconds", "span_text", "fields",
           "markdown_line"]
