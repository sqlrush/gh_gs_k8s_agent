"""持锁会话是不是自动清理(autovacuum)、是不是防回卷 —— 处置话术和普通业务会话不同(v1.6.2)。

锁等待分析(lockwait 此刻)与应急快报(diagnose.py emergency)给根会话写处置时共用这里。

  · **防回卷的自动清理**(语句带 "to prevent wraparound"):不该取消或断开。取消后表的事务号年龄仍超阈值,
    自动清理很快重新发起,已扫过的部分要重来,锁还会再拿;正确做法是让它做完,把被它挡住的操作(多是 DDL、
    手工维护)撤回、改到清理完成后,要加快清理由 DBA 评估自动清理的限速参数。
    原先照搬普通会话的话术「先请应用负责人核对事务归属…DBA 才可人工取消」,把人往取消它的方向引。
  · **普通自动清理**:挡住别人的锁请求时一般会被数据库自己取消让路,仍持续挡住时先核对是不是防回卷。

只认会话自己报出来的身份(应用名、语句开头),不猜。
"""
from __future__ import annotations

import re

_AUTOVAC_APP = re.compile(r"autovac", re.I)
_AUTOVAC_QUERY = re.compile(r"^\s*autovacuum\s*:", re.I)
_WRAPAROUND = re.compile(r"to\s+prevent\s+wraparound", re.I)

WRAPAROUND = "wraparound"
AUTOVACUUM = "autovacuum"

WRAPAROUND_ADVICE = (
    "持锁方是防回卷的自动清理（autovacuum，语句带 to prevent wraparound），不要取消或断开它：取消后表的事务号年龄"
    "仍超过阈值，自动清理很快会重新发起，已扫过的部分要重来，锁还会再拿。让它做完；被它挡住的操作（多为 DDL 或"
    "手工维护）先由发起方撤回，改到清理完成后再执行。要加快清理，由 DBA 评估自动清理的限速参数"
    "（autovacuum_vacuum_cost_delay / autovacuum_vacuum_cost_limit）。")
AUTOVACUUM_ADVICE = (
    "持锁方是自动清理（autovacuum，不是防回卷）。普通自动清理挡住别人的锁请求时一般会被数据库自己取消让路；"
    "仍持续挡住时先核对它是不是防回卷清理，再由 DBA 评估。")


def autovacuum_kind(app, query) -> str:
    """'wraparound' / 'autovacuum' / ''(不是自动清理)。"""
    a, q = str(app or ""), str(query or "")
    if not (_AUTOVAC_APP.search(a) or _AUTOVAC_QUERY.match(q)):
        return ""
    return WRAPAROUND if _WRAPAROUND.search(q) else AUTOVACUUM


def advice(kind: str) -> str:
    return {WRAPAROUND: WRAPAROUND_ADVICE, AUTOVACUUM: AUTOVACUUM_ADVICE}.get(kind, "")
