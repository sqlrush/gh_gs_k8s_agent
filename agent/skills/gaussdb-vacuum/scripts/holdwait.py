"""回收阻塞源里,自己正在等锁、排在挡它那个会话后面的持有者:它是被挡方,不算阻塞源(1.6.2)。

缘由(试跑发现):持有最老 xmin 的会话本身可能正排在锁队列里 —— 例如一条被 lazy VACUUM 挡住的 DDL,快照只有十来分钟。
报告原先照常写它「持有当前最老的 xmin」、还因为它给每张有死元组的表都打上 R4,模型就把这条被挡的 DDL 当成问题源头。
现在用白名单已有的 lockwait.chain(pg_thread_wait_status 的阻塞边,一次查询、只返回在等的会话)认出这种持有者:
它在等锁,而且挡它的那个会话的事务比它还老(或挡它的是 lazy VACUUM / 查不到年龄)—— 它是排在后面的被挡方,
从阻塞源里拿掉,报告单列一行交代。它的事务比挡它的会话还老时(长事务做到一半才撞上锁),它照旧是阻塞源。
取不到阻塞边时一个都不拿掉,不猜。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from typing import Dict, Mapping, Optional, Tuple

import common
from common import access
from common.grmp.values import as_float, is_null

import rules

CHAIN_SCRIPT = "lockwait.chain"


def edges(runner) -> Dict[str, str]:
    """在等锁的会话 → 挡住它的会话(都是 sessionid 文本)。取不到返回空字典。"""
    try:
        rows = runner.run(CHAIN_SCRIPT, {})
    except (access.QueryError, common.DBError):
        return {}
    return {str(r.get("sessionid")): str(r.get("block_sessionid")) for r in rows or []
            if not is_null(r.get("sessionid")) and not is_null(r.get("block_sessionid"))}


def _who(sid: str, workers, holders) -> str:
    """挡住它的那个会话怎么称呼:autovacuum worker 带上它在清的语句,持有者用持有者标签,其余只写会话号。"""
    for w in workers or ():
        if str(w.get("sessionid")) == sid or str(w.get("pid")) == sid:
            return "autovacuum worker（会话 %s，%s）" % (sid, str(w.get("query") or "").strip()[:80])
    for h in holders or ():
        if str(h.get("sessionid")) == sid:
            return rules.holder_label(h)
    return "会话 %s" % sid


def _age(row) -> Optional[float]:
    age = (row or {}).get("xmin_age_s", (row or {}).get("xact_age_s"))
    return None if is_null(age) else as_float(age)


def _row_of(sid: str, holders) -> Optional[Mapping]:
    for h in holders or ():
        if sid in (str(h.get("sessionid")), str(h.get("pid"))):
            return h
    return None


def queued_behind(blocker: Mapping, by_sid: str, holders) -> bool:
    """它是不是排在挡它的会话后面:挡它的会话事务不比它新(或查不到年龄)就是;它比挡它的还老 = 真长事务,不是。"""
    mine, theirs = _age(blocker), _age(_row_of(by_sid, holders))
    return mine is None or theirs is None or theirs >= mine


def line(blocker: Mapping, by: str) -> str:
    """报告里单列的一行:谁、事务持续多久、被谁挡住。"""
    age = _age(blocker)
    span = "" if age is None else "，已持续 %.0f 秒" % age
    by = (" " if by[:1].isascii() else "") + by + (" " if by[-1:].isascii() else "")
    return "%s%s，正在等锁、被%s挡住" % (blocker.get("identifier") or "?", span, by)


def split(blockers, chain: Mapping[str, str], workers, holders) -> Tuple[list, list]:
    """返回 (仍算阻塞源的, 排在锁队列里的被挡方那几行文字);不改原列表与字典。"""
    kept, waiting = [], []
    for x in blockers:
        sid = str(x.get("sessionid") or "")
        by_sid = chain.get(sid) if x.get("source") == "xmin_holder" and sid else None
        if by_sid and queued_behind(x, by_sid, holders):
            waiting.append(line(x, _who(by_sid, workers, holders)))
        else:
            kept.append(x)
    return kept, waiting
