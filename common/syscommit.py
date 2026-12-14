"""排行里的事务提交语句(COMMIT / END 单独成句)—— Top SQL 排除系统 SQL 时的特例。

**为什么要单独对待。** syssql 把 SET / COMMIT / ROLLBACK 这些会话设置与事务控制一律当非业务 SQL 排除:连接池
与驱动每次都发,调用次数上千,不排除会把业务 SQL 挤出榜。但同步提交变慢(写日志落盘慢、同步备确认慢)时,
慢的恰恰就是 COMMIT:每条业务事务都卡在提交上,业务语句本身的耗时不变。这时 COMMIT 被排除,Top SQL 里就看不到
元凶,表尾只剩一行「另有 N 条系统 SQL 未列入(合计很多秒)」,而技能约定那一行不转述。

所以调用方(Top SQL)可以传一个 CommitCheck:
  · 事务提交的平均耗时超过慢提交门槛(且调用次数够多,不是偶发的一次大事务提交)时,不排除、照常入榜,
    并另说一句为什么它在榜上、该往哪里查(见 PROMOTED_NOTE / HINT);
  · 没超过门槛的照旧排除,条数、合计秒数、调用次数另记,在表尾那行里点名(syssql.Screening.footer)。
不传(健康检查、WDR、慢 SQL 等现有调用方)= 原行为,一字不变。

**提交等的是什么。** 提交的耗时几乎全在等:写日志落盘、等同步备回确认。等待占比接近 100% 是常态,不能拿来判
「被锁挡住」—— 往 gaussdb-lockwait 里找不到它们。该看的是复制(同步备落后在哪一段、同步提交的设置)与日志
写入类等待事件。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Optional

# 慢提交门槛:本地盘同步提交、同机房同步备,一次提交通常在几毫秒以内;平均到 20 ms 以上,
# 每条业务事务都要多等一截,已经是值得点名的变慢。
COMMIT_SLOW_AVG_MS = 20.0
# 调用次数下限:一两次大事务的提交可以很慢(要落一大段日志),那不是提交机制变慢。
COMMIT_MIN_CALLS = 50

# COMMIT / END 单独成句(可带 TRANSACTION / WORK 与分号);BEGIN … END 匿名块不算(正文里还有别的)
_COMMIT_RE = re.compile(r"(?is)^\s*(?:commit|end)(?:\s+(?:transaction|work))?\s*;?\s*$")
_COMMENT_RE = re.compile(r"(?s)/\*.*?\*/|--[^\n]*")

HINT = ("%s 是事务提交(COMMIT / END):提交的耗时几乎全在等写日志落盘、等同步备回确认,等待占比接近 100%% 是常态,"
        "不是被锁挡住,也不是语句自己慢 —— gaussdb-lockwait 里找不到它们。平均耗时明显变长时,"
        "看 gaussdb-health 的复制维度(同步备落后在哪一段、同步提交的设置)和 gaussdb-waitevent 的日志写入类等待。")
PROMOTED_NOTE = ("事务提交(COMMIT / END)默认按会话与事务控制排除;%s 的平均耗时超过 %d ms 的慢提交门槛,"
                 "照常列在榜上 —— 每条业务事务都卡在提交上,要转告用户。")


def is_commit(sql_text: Optional[str]) -> bool:
    """正文是不是单独成句的事务提交(注释不算)。"""
    body = _COMMENT_RE.sub(" ", str(sql_text or ""))
    return bool(_COMMIT_RE.match(body))


def is_slow(avg_ms: Optional[float], calls: Optional[float]) -> bool:
    """平均耗时过门槛、调用次数也够多,才算提交机制变慢。取不到数(None)一律不算。"""
    try:
        return (avg_ms is not None and calls is not None
                and float(avg_ms) >= COMMIT_SLOW_AVG_MS and float(calls) >= COMMIT_MIN_CALLS)
    except (TypeError, ValueError):
        return False


def _num(value) -> Optional[float]:
    try:
        return None if value is None or value == "" else float(value)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class CommitCheck:
    """调用方告诉 syssql.screen 怎么从一行里取平均耗时(ms)与调用次数。"""
    avg_ms: Callable
    calls: Callable

    def slow(self, row) -> bool:
        return is_slow(_num(self.avg_ms(row)), _num(self.calls(row)))

    def calls_of(self, row) -> int:
        n = _num(self.calls(row))
        return int(n) if n is not None else 0


def footer_text(count: int, seconds: float, calls: int, seconds_text: Callable[[float], str]) -> str:
    """表尾那行括号里的一段:「其中事务提交 K 条、合计 Y 秒、平均 Z ms」。没有就空串。"""
    if count <= 0:
        return ""
    avg = "、平均 %.1f ms" % (seconds * 1000.0 / calls) if calls > 0 else ""
    return "其中事务提交 %d 条、合计 %s 秒%s" % (count, seconds_text(seconds), avg)


def promoted_note(labels: str) -> str:
    return PROMOTED_NOTE % (labels, int(COMMIT_SLOW_AVG_MS)) if labels else ""
