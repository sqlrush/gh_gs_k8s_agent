"""此刻模式(lockwait 不带 --from)的「结论」一节与轮流互等识别(v1.6.2)。

**结论放在输出最前面。** 等待会话多时整份输出上万字,根阻塞者的应用、账号、状态、事务时长原先只在末尾的
「快速恢复操作」里;只读前一段的人(和评审)看不到。这里在表头计数之后先给每个根一行。

**轮流互等。** lockwait.pairs(pg_locks 成对)与 lockwait.chain(pg_thread_wait_status 的边)是先后两条查询。
两个会话交替持锁、彼此短暂等待(例如同一个批处理被并发跑了两份,按批轮流拿同一批行)时,两次查询之间方向已经
翻了:成对明细是「A 等 B」,阻塞链却是「B 等 A」。原先按阻塞链把 A 当成根、又因成对明细里 A 不是持有方而报
「未能确认根 holder,未生成任何恢复操作」,「等待方语句运行秒数」又是整条语句(如存储过程调用)已跑的时长 ——
读起来像一个会话被挡了几十分钟。这里认出方向相反的那几对,直接写明是轮流互等、没有固定的根。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from collections import Counter

from common import lockholder
from common.reentry_guard import stop_text
from common.grmp.values import as_int, is_null

import hotqueue
import recovery
import render

ROOTS_SHOWN = 3        # 结论里逐个写出的根
INTERMEDIATE_SHOWN = 2  # 结论里写出的中间一环
INTERMEDIATE_MIN = 2    # 直接挡住至少这么多个会话的中间一环才写进结论
DUP_MIN_STATEMENT_S = 60.0  # 「同一作业跑了两份」:等待方这条语句至少已运行这么久
DUP_RATIO = 10.0            # 且至少是持有方当前事务时长的这么多倍(语句里在分批提交)


def _sid(p: dict, role: str) -> int:
    return as_int(p.get(role + "_sessionid"))


def flipped(rep) -> list:
    """成对明细是 W 等 H、阻塞链却只有 H 等 W 的那几对(两次查询之间方向翻了)。同时有两个方向的边是死锁环,不算;
    成对明细里 H 自己还在等别的会话的也不算 —— 那是排队(H 排在别人后面,阻塞链把队列顺序记反了),不是两边轮流持锁。"""
    edges = set(rep.edges)
    waits_on: dict = {}
    for p in rep.counted:
        waits_on.setdefault(_sid(p, "waiter"), set()).add(_sid(p, "holder"))
    out, seen = [], set()
    for p in rep.counted:
        w, h = _sid(p, "waiter"), _sid(p, "holder")
        if waits_on.get(h, set()) - {w}:
            continue
        if (h, w) in edges and (w, h) not in edges and (w, h) not in seen:
            seen.add((w, h))
            out.append(p)
    return out


def _num(value):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def duplicate_pairs(rep) -> list:
    """方向没翻、但看得出是「同一作业跑了两份」的那几对:持有方与等待方在执行同一条语句,持有方正在执行,
    而它当前的事务比等待方这条语句短得多(语句里在分批提交、每批很快放锁)。两条查询间方向翻了的归 flipped()。
    热点行上一群会话跑同一条 UPDATE 排队时,持有方事务一般比等待方语句还早开始,不会落进来;持有方自己也在等锁
    (排队里的前一个)的也不算 —— 同一作业的两份里,此刻持锁的那份不在等任何人。"""
    flips = {(_sid(p, "waiter"), _sid(p, "holder")) for p in flipped(rep)}
    waiting = set(rep.roots) | {_sid(p, "waiter") for p in rep.counted}
    out, seen = [], set()
    for p in rep.counted:
        w, h = _sid(p, "waiter"), _sid(p, "holder")
        key = frozenset((w, h))
        if (w, h) in flips or key in seen or h in waiting or not _same_statement(p):
            continue
        if p.get("queued_behind") or str(p.get("holder_state") or "").lower() != "active":
            continue
        stmt_s, xact_s = _num(p.get("waiter_wait_s")), _num(p.get("holder_xact_age_s"))
        if stmt_s is None or xact_s is None or stmt_s < DUP_MIN_STATEMENT_S or stmt_s < DUP_RATIO * max(xact_s, 0.1):
            continue
        seen.add(key)
        out.append(p)
    return out


def taking_turns(rep) -> list:
    """没有固定的根的那几对:两条查询之间方向翻了的轮流互等 + 同一作业跑了两份。"""
    return flipped(rep) + duplicate_pairs(rep)


def flip_sessions(rep) -> set:
    out = set()
    for p in taking_turns(rep):
        out.update((_sid(p, "waiter"), _sid(p, "holder")))
    return out


def _holder_row(rep, sid: int):
    return next((p for p in rep.counted if _sid(p, "holder") == sid and not p.get("queued_behind")), None)


def _value(v, unit: str = "") -> str:
    return "未取到" if is_null(v) or str(v).strip() == "" else "%s%s" % (v, unit)


def root_line(sid: int, p, blocked: int) -> list:
    """根阻塞者一行(应用、账号、状态、事务时长、挡住多少)+ 最后可见语句;自动清理再加一行处置要点。"""
    if p is None:
        return ["- **根阻塞者**：会话 %s，直接或间接挡住 %d 个会话（它不在成对明细的持有方里，应用、账号、状态未取到；"
                "见下面「快速恢复操作」）" % (sid, blocked)]
    out = ["- **根阻塞者**：会话 %s（pid %s）｜应用 %s｜账号 %s｜状态 %s｜事务已持续 %s｜直接或间接挡住 %d 个会话"
           % (sid, _value(p.get("holder_pid")), _value(p.get("holder_app")), _value(p.get("holder_user")),
              _value(p.get("holder_state")), _value(p.get("holder_xact_age_s"), " 秒"), blocked),
           "  - 最后可见语句：%s" % (render.truncate(str(p.get("holder_query") or "").strip(), 120) or "（取不到）")]
    kind = lockholder.autovacuum_kind(p.get("holder_app"), p.get("holder_query"))
    if kind:
        out.append("  - " + lockholder.advice(kind))
    return out


def _same_statement(p: dict) -> str:
    w = " ".join(str(p.get("waiter_query") or "").split())
    h = " ".join(str(p.get("holder_query") or "").split())
    return w if w and w == h else ""


def _wait_bound(p: dict) -> str:
    return ("  - 「等待方语句已运行」（%s）是等待方当前语句已经运行的时长，不是这一次锁等待的时长；持有方当前事务"
            "已持续 %s，每次锁等待最多这么久。"
            % (_value(p.get("waiter_wait_s"), " 秒"), _value(p.get("holder_xact_age_s"), " 秒")))


def _dup_who(p: dict) -> str:
    """两份各是谁(会话号、pid);各自已执行多久、入参是否相同,是存储过程调用时 procinfo 列得出来(判断进度的依据)。"""
    return ("会话 %s（pid %s）、会话 %s（pid %s）；是存储过程调用时，各份已执行多久、入参是否相同用 gaussdb-procinfo 看"
            % (_sid(p, "waiter"), _value(p.get("waiter_pid")), _sid(p, "holder"), _value(p.get("holder_pid"))))


def _duplicate_advice(p: dict, stmt: str) -> str:
    """处置口径与 procinfo 一致(common/reentry_guard.stop_text):先暂停自动重试 → 按依据判断保留哪份 → 数据安全 →
    整条需人工执行 → 止血之后防复发。"""
    return ("  - **两个会话在执行同一条语句**（%s，应用 %s / %s）：多半是同一个作业被重复拉起了两份、按批轮流拿同一批行。%s"
            % (render.truncate(stmt, 80), _value(p.get("waiter_app")), _value(p.get("holder_app")),
               stop_text(_dup_who(p), indent="    ")))


DONT_KILL = "  - 不要按「找根会话、结束它」处理；调大锁等待超时（lockwait_timeout）也解决不了交替持锁。"


def mutual_line(p: dict) -> list:
    w, h = _sid(p, "waiter"), _sid(p, "holder")
    out = ["- **轮流互等**：会话 %s 与 %s —— 取成对明细时 %s 在等 %s，紧接着取阻塞链时已变成 %s 在等 %s"
           "（两次查询相隔不到一秒）。两边交替持锁、彼此短暂等待，没有固定的根，也不是数据库会报错的死锁"
           "（死锁会被检测出来并中止一方）。" % (w, h, w, h, h, w), _wait_bound(p)]
    stmt = _same_statement(p)
    if stmt:
        out.append(_duplicate_advice(p, stmt))
    return out + [DONT_KILL]


def duplicate_line(p: dict) -> list:
    """方向没翻、但持有方事务远短于等待方语句、两边同一条语句:同一作业的两份按批轮流持锁。"""
    w, h = _sid(p, "waiter"), _sid(p, "holder")
    return ["- **同一作业的两份在互相等待**：会话 %s 在等 %s，两边执行的是同一条语句；持有方当前事务才持续 %s，"
            "等待方这条语句却已运行 %s —— 语句里在分批提交、每批很快放锁，两边按批轮流持锁、彼此短暂等待，"
            "此刻谁挡谁只是采样那一瞬间的方向，没有固定的根，也不是死锁。"
            % (w, h, _value(p.get("holder_xact_age_s"), " 秒"), _value(p.get("waiter_wait_s"), " 秒")),
            _duplicate_advice(p, _same_statement(p)), DONT_KILL]


def _waiter_row(rep, sid: int):
    rows = [p for p in rep.counted if _sid(p, "waiter") == sid]
    return next((p for p in rows if not p.get("queued_behind")), rows[0] if rows else None)


def intermediate_lines(rep) -> list:
    """自己在等根、后面又排着好几个会话的等锁请求(如等锁的 DDL 后面排着一队业务会话)。排队的那些与已持锁者并不
    冲突,只是排在这个请求后面(lockwait.py 的 queued_behind);处置有两条路 —— 结束根事务,或先撤回这个请求 ——
    所以在结论里点出来。热点行上已经拿到行锁、在等事务号的第一个等待者不算:撤回它,下一个照样排在后面。"""
    queued = Counter(_sid(p, "holder") for p in rep.counted if p.get("queued_behind"))
    out = []
    for sid, n in queued.most_common():
        root = rep.roots.get(sid)
        if n < INTERMEDIATE_MIN or root is None or root == sid:
            continue
        p = _waiter_row(rep, sid) or {}
        stmt = render.truncate(" ".join(str(p.get("waiter_query") or "").split()), 100)
        out.append("- **中间一环**：会话 %s（应用 %s）自己在等根会话 %s，后面又排着 %d 个会话（它们与已持锁者并不冲突，"
                   "是排在这个等锁请求后面）%s。处置有两条路：结束根事务后它会接着执行、后面的会话还要等它做完；"
                   "也可以先撤回这个请求、放开后面的会话 —— 要不要撤回由应用或变更负责人决定。"
                   % (sid, _value(p.get("waiter_app")), root, n, "；它的语句：%s" % stmt if stmt else ""))
        if len(out) >= INTERMEDIATE_SHOWN:
            break
    return out


def conclusion(rep, root_groups: dict) -> list:
    """「## 结论」:每个根一行(按挡住的会话数从多到少,最多 ROOTS_SHOWN 个)、挡住多个会话的中间一环,再加轮流互等。"""
    flips = flipped(rep)
    mutual = flip_sessions(rep)
    lines = ["## 结论\n"]
    roots = [(r, b) for r, b in root_groups.items() if r not in mutual]
    for root, blocked in roots[:ROOTS_SHOWN]:
        holder = _holder_row(rep, root)
        lines.extend(root_line(root, holder, len(blocked)))
        lines.extend(hotqueue.lines(rep, holder, blocked))   # 高频短事务排队、按应用汇总、自治事务(v1.7.3)
    if len(roots) > ROOTS_SHOWN:
        lines.append("- 另有 %d 个根，见下面「阻塞链与根」。" % (len(roots) - ROOTS_SHOWN))
    lines.extend(intermediate_lines(rep))
    for p in flips:
        lines.extend(mutual_line(p))
    for p in duplicate_pairs(rep):
        lines.extend(duplicate_line(p))
    if len(lines) == 1:
        return []
    return lines + [""]


def hot_recovery_note(rep, root_groups: dict) -> str:
    """快速恢复操作前的提醒:根是高频短事务排队里排在最前的那个时,列出的根会话操作不是止血(v1.7.3)。"""
    return hotqueue.recovery_note(rep, root_groups, _holder_row)


def root_entry(root: int, blocked: list, mutual: set) -> str:
    """「阻塞链与根」里的一行:等待者多时只列前几个会话号(原先 300 个会话号写成一行约 5 KB)。"""
    tail = "（与对方轮流互等，不是固定的根，见结论）" if root in mutual else ""
    return "- 根会话 %s 最终挡住 %d 个会话：%s%s" % (root, len(blocked), recovery.ids_text(blocked), tail)


def _mutual_action(p: dict) -> str:
    w, h = _sid(p, "waiter"), _sid(p, "holder")
    if _same_statement(p):
        return "> - 会话 %s ⇄ %s（同一条语句）：%s" % (w, h, stop_text(_dup_who(p), indent=">   "))
    return ("> - 会话 %s ⇄ %s（不同语句）：需人工排查 —— 由应用负责人核对两边的加锁顺序和批次划分，"
            "让两边按同一顺序取行或错开执行。" % (w, h))


def mutual_recovery(pairs: list) -> str:
    """快速恢复操作里的轮流互等:没有固定的根,不生成结束会话的操作;按是否同一条语句给应用侧的处置。"""
    if not pairs:
        return ""
    return ("\n\n> **%d 对是轮流互等或同一作业的两份在互相等待**（见最前面的结论）：没有固定的根，不生成结束会话的操作，"
            "不要「找根会话、结束它」：\n" % len(pairs) + "\n".join(_mutual_action(p) for p in pairs))
