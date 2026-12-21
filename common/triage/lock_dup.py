"""锁链的持锁方与等待方在跑同一条语句(同一过程、同一入参)(1.6.2)。

**为什么要有。** 同一个过程被调度重复拉起两份时,两份在同一批行(或同一个取号行)上轮流互等:锁链上看是普通的
「根会话持锁挡住一个等待会话」,首诊的候选写成「根会话持锁阻塞后续请求」,处置是请应用核对持锁会话的进度,
旁边还列着锁等待超时参数 —— 模型就答成普通持锁、去调超时,漏掉「同一过程被拉起了两份」这个根因。

持锁方语句与挡住的等待方语句(去掉多余空白、大小写与结尾分号后)完全相同时,候选改写成重复拉起,处置改成
「查清为什么拉起了两份、只保留一份、加防重入」,锁等待超时参数不再挂在这个候选上(它与根因无关)。
"""
from __future__ import annotations

import re
from typing import Any

from ..reentry_guard import DATA_SAFETY, STOP_PAUSE, STOP_PICK
from . import lock_hot

TITLE = "同一过程（同一语句、同一入参）被重复拉起，两份轮流相互等锁"
BASIS = "锁链上持锁方与等待方执行的是同一条语句、同一组入参。"
VERIFY = "复查同一语句只剩一份在执行，锁链上不再出现两份互等，过程的进度恢复正常。"
RISK = "被取消的那一份只回滚它当前未提交的一批，需作业负责人确认保留哪一份、取消后不会重复处理数据。"
_HOLDER = "，持锁方语句 "
_SPACE = re.compile(r"\s+")


def _norm(sql: Any) -> str:
    return _SPACE.sub(" ", str(sql or "")).strip().rstrip(";").strip().lower()


def holder_statement(item: Any) -> str:
    summary = str(getattr(item, "summary", "") or "")
    return summary.partition(_HOLDER)[2].strip() if _HOLDER in summary else ""


def duplicate_statement(item: Any) -> str:
    """持锁方与它挡住的某个等待方在跑同一条语句时,返回这条语句;否则空串。"""
    if getattr(item, "source", "") != "triage.lock_chain" or getattr(item, "metric", "") != "root_waiters":
        return ""
    if lock_hot.rotating(item):   # 一长队会话排在很短的事务后面:是热点排队,不是两份互等(v1.7.3)
        return ""
    holder = holder_statement(item)
    if not _norm(holder):
        return ""
    ids = {str(obj) for obj in getattr(item, "objects", ()) or ()}
    for waiter in getattr(item, "waiter_statements", ()) or ():
        if not isinstance(waiter, dict):
            continue
        holder_id = str(waiter.get("holder_sessionid") or "")
        if holder_id and holder_id not in ids:
            continue
        if _norm(waiter.get("query")) == _norm(holder):
            return holder
    return ""


def fix_text(owner: str) -> str:
    """处置口径与 lockwait / procinfo 一致(common/reentry_guard):先暂停自动重试 → 按依据判断保留哪份 → 数据安全 → 防重入。"""
    return ("请%s核对同一过程为什么被同时拉起了两份（调度重复触发、失败重试或手工补跑）。" % owner
            + "%s；%s；%s；并在过程或调度侧加上同一批次只允许一份在跑的互斥（防重入）。" % (STOP_PAUSE, STOP_PICK, DATA_SAFETY))
