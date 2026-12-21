"""此刻模式「结论」里的高频短事务排队与按应用汇总(v1.7.3)。

**为什么要有。** 小表的一行被高频「先锁后改」(取号、计数这类)时,锁链上总有一个根会话挡住一长队会话,结论原先
只写「根阻塞者 … 事务已持续 0.5 秒 … 挡住 172 个会话」,读的人就把根因定成这个会话长时间持锁、建议结束它。
其实它的事务只持续几百毫秒,做完就放锁,下一个顶上来;结束它,排队照旧。判据与首诊的锁候选一致
(common/triage/lock_hot.py):根会话 active、当前事务不超过 MAX_XACT_S 秒、挡住至少 MIN_WAITERS 个会话,并且
等待方语句最长已运行的秒数超过根会话的事务时长,或一半以上的等待方与根会话执行同一条语句。

**按应用汇总。** 等待方与持锁方按应用、账号各数一遍;应用名是 autonomoustransaction 的是自治事务会话
(过程里声明了 PRAGMA AUTONOMOUS_TRANSACTION,每次调用由数据库在本机另开一个会话),它们的调用方不在锁链上 ——
在调用里干等、没有等待事件,下一步要取过程定义、到会话视图里找调用方。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from collections import Counter

from common.grmp.values import as_int
from common.triage import autonomous, lock_hot

TOP_APPS = 4


def _num(value):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _norm(sql) -> str:
    return " ".join(str(sql or "").split()).rstrip(";").strip().lower()


def _blocked_pairs(rep, blocked) -> list:
    ids = set(blocked)
    return [p for p in rep.counted if as_int(p.get("waiter_sessionid")) in ids]


def _same_share(pairs: list, holder_sql: str) -> float:
    target = _norm(holder_sql)
    queries = [_norm(p.get("waiter_query")) for p in pairs if _norm(p.get("waiter_query"))]
    if not target or not queries:
        return 0.0
    return sum(q == target for q in queries) / len(queries)


def rotating(rep, p, blocked) -> bool:
    """这个根是高频短事务排队里排在最前的那一个(判据见模块说明)。"""
    if p is None or str(p.get("holder_state") or "").lower() != "active" or len(blocked) < lock_hot.MIN_WAITERS:
        return False
    age = _num(p.get("holder_xact_age_s"))
    if age is None or age > lock_hot.MAX_XACT_S:
        return False
    pairs = _blocked_pairs(rep, blocked)
    waited = max((w for w in (_num(x.get("waiter_wait_s")) for x in pairs) if w is not None), default=None)
    return (waited is not None and waited > age) or \
        _same_share(pairs, p.get("holder_query")) >= lock_hot.SAME_STATEMENT_SHARE


def _apps(rows: list, app_key: str, user_key: str, sid_key: str) -> str:
    seen, counts, users = set(), Counter(), {}
    for r in rows:
        sid = as_int(r.get(sid_key))
        if sid in seen:
            continue
        seen.add(sid)
        app = str(r.get(app_key) or "").strip() or "未标应用"
        counts[app] += 1
        users.setdefault(app, set()).add(str(r.get(user_key) or "").strip() or "未取到")
    parts = ["%s %d 个（账号 %s）" % (app, n, "、".join(sorted(users[app]))) for app, n in counts.most_common(TOP_APPS)]
    rest = sum(n for _, n in counts.most_common()[TOP_APPS:])
    return "、".join(parts) + ("，其余 %d 个" % rest if rest else "")


def app_line(rep, blocked) -> str:
    """等待方、持锁方(含排在前面的等锁请求)按应用和账号汇总。"""
    pairs = _blocked_pairs(rep, blocked)
    if not pairs:
        return ""
    return "  - 按应用汇总：等待方 %s；持锁方（含排在它前面的等锁会话）%s" % (
        _apps(pairs, "waiter_app", "waiter_user", "waiter_sessionid"),
        _apps(pairs, "holder_app", "holder_user", "holder_sessionid"))


def is_autonomous(rep, p, blocked) -> bool:
    apps = {str((p or {}).get("holder_app") or "").strip().lower()}
    apps |= {str(x.get("waiter_app") or "").strip().lower() for x in _blocked_pairs(rep, blocked)}
    return autonomous.APP in apps


def lines(rep, p, blocked, session: str = "") -> list:
    """根会话一行之后接的说明:高频短事务排队(不要结束根会话)、按应用汇总、自治事务会话与下一步。"""
    out = []
    hot = rotating(rep, p, blocked)
    if hot:
        pairs = _blocked_pairs(rep, blocked)
        age = _num(p.get("holder_xact_age_s"))
        waited = max((w for w in (_num(x.get("waiter_wait_s")) for x in pairs) if w is not None), default=None)
        share = _same_share(pairs, p.get("holder_query"))
        facts = ["根会话当前事务只持续 %.1f 秒，却挡住 %d 个会话" % (age or 0.0, len(blocked))]
        if waited is not None and age is not None and waited > age:
            facts.append("等待方语句最长已运行 %.1f 秒，比根会话的事务还长，锁在等待期间已经换过手" % waited)
        if share >= lock_hot.SAME_STATEMENT_SHARE:
            facts.append("采到语句的等待方里 %.0f%% 与根会话执行同一条语句" % (share * 100))
        out.append("  - **高频短事务在同一对象上排队，不是单一会话长时间持锁**：%s。此刻的根只是采样那一瞬间排在最前的那个。"
                   % "，".join(facts))
        out.append("  - " + lock_hot.DONT_KILL + "止血是降低打到这一对象的并发：找出执行这条语句（或其所在过程）的应用和作业，"
                   "先暂停或降低批量作业的并发；根治是消除单行串行加锁（序列、号段、热点分散）。")
    if len(blocked) >= lock_hot.MIN_WAITERS:
        line = app_line(rep, blocked)
        if line:
            out.append(line)
    if is_autonomous(rep, p, blocked):
        s = " --session %s" % (session or "<句柄>")
        out.append("  - **自治事务会话**：" + autonomous.NOTE + "调用方不在锁链上，要在会话视图里找：同账号、此刻活跃、"
                   "没有等待事件、正在执行过程调用的会话，按应用汇总（首诊「活跃前台会话按等待状态」一行里的「在 CPU 上」"
                   "多半就是它们）。")
        out.append("  - **下一步**：" + autonomous.NEXT_STEP +
                   "命令：`python3 $GSDB_SKILLS_DIR/gaussdb-procinfo/scripts/procinfo.py%s <schema.过程名>`" % s)
    return out


def recovery_note(rep, root_groups: dict, holder_row) -> str:
    """快速恢复操作前的提醒:有根是高频短事务排队时,下面列出的根会话操作不是止血。"""
    hot = [r for r, b in root_groups.items() if rotating(rep, holder_row(rep, r), b)]
    if not hot:
        return ""
    return ("> **会话 %s 是高频短事务排队里排在最前的那个**（见最前面的结论）：%s下面为它列出的核对与取消只在它确实"
            "长时间不放锁时才适用。\n" % ("、".join(str(r) for r in hot[:3]), lock_hot.DONT_KILL))
