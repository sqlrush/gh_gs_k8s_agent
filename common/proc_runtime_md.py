"""common/proc_runtime.py 结果的 Markdown / JSON 渲染(procinfo / proctune 的 ## Runtime Attribution 里用)。

写法:取到了照实列;取不到写原因,不说成「没有」;累计值写明口径(自统计重置以来、不分哪一次调用)。
"""
from __future__ import annotations

import collections
from dataclasses import asdict
from typing import Dict, List, Optional

from .proc_runtime import MAX_ROWS_SHOWN, Runtime, RunningCall, StmtStat, args_key
from .reentry_guard import REENTRY_GUARD, REENTRY_GUARD_BRIEF, STOP_BRIEF, stop_text

SLOW_STMT_MS = 1000   # 单次平均到这个毫秒数才点名「先看它」(与下一步第 1 步 slowsql 的门槛一致)
WAIT_HEAVY_PCT = 50   # 总耗时里不在 CPU、数据 IO 上的占比到这个数,写成「花在等待上」(先说等待,再说是推算值、可能的种类)
MIN_SPLIT_SEC = 1.0   # 总耗时不到 1 秒的不算占比(太小,看不出什么)

_CALL_HEAD = ("| pid | sessionid | 用户 | 应用 | 客户端 | 本次调用已执行(秒) | 当前事务已执行(秒) | 等待 | 被谁阻塞(sessionid) "
              "| 入参 |")
_STMT_HEAD = "| 源码行 | SQL_ID | 执行次数 | 总耗时(秒) | 平均(毫秒) | CPU / 数据 IO / 其他(%) | 语句(前 80 字符) |"
# 不写「## 」开头的节名:摘要截取、分节都按「## 节名」找位置
LINE_NO_NOTE = ("> 行首数字是行号,与结构发现(Structural Findings)、运行时归因(Runtime Attribution)里的源码行"
                "同一口径;引用代码时去掉行号。\n")


def numbered_source(body: str) -> str:
    """## Procedure Source 的源码逐行带行号:报告里的源码行(结构发现、语句统计对上的行)按过程体第 1 行起算,
    源码清单不带行号时模型只能数行、容易报错行号。口径与 proc_runtime.tokens 相同(1 + 前面的换行数)。"""
    if not body.strip():
        return body
    lines = body.rstrip("\n").split("\n")
    width = len(str(len(lines)))
    return "\n".join(("%*d | %s" % (width, i, line)).rstrip() for i, line in enumerate(lines, 1))


def _cell(text: str) -> str:
    return (text or "-").replace("|", "\\|").replace("\n", " ")


def _call_row(c: RunningCall) -> str:
    cells = (c.pid, c.sessionid, c.user, c.app, c.client, str(c.call_sec), str(c.xact_sec), c.wait, c.blocked_by, c.args)
    return "| " + " | ".join(_cell(x) for x in cells) + " |"


def _same_args(calls) -> Dict[str, int]:
    """入参相同(按 args_key 比)的几份:键是第一份的入参原文。"""
    counts = collections.Counter(args_key(c.args) for c in calls)
    first = {}
    for c in calls:
        first.setdefault(args_key(c.args), c.args)
    return {first[k]: n for k, n in counts.items() if n > 1}


def _call_notes(calls) -> List[str]:
    notes = ["- 「本次调用已执行」从 CALL 开始算;过程里按批提交时「当前事务已执行」只是当前这一批,判断跑了多久看前者。"]
    if len(calls) > 1:
        notes.append("- 同一过程此刻有 %d 份在跑。" % len(calls))
        for args, n in _same_args(calls).items():
            notes.append("- 其中 %d 份入参相同 `%s`:**可能被重复拉起** —— 同一批数据同时在被处理,"
                         "先核对调度是否重复触发或自动重试。" % (n, args))
    mine = {c.sessionid for c in calls}
    for c in calls:
        if c.blocked_by and c.blocked_by in mine:
            notes.append("- sessionid %s 正在等 sessionid %s,后者也在执行这个过程:同一过程的两份在争同样的数据。"
                         % (c.sessionid, c.blocked_by))
    steps = _stop_steps(calls)
    if steps:
        notes += steps
    elif _needs_guard(calls):
        notes.append("- " + REENTRY_GUARD)
    return notes


def _needs_guard(calls) -> bool:
    """同一过程入参相同的几份在跑,或其中一份在等另一份:要给防重入的防复发措施。"""
    mine = {c.sessionid for c in calls}
    return bool(_same_args(calls)) or any(c.blocked_by and c.blocked_by in mine for c in calls)


def _dup_groups(calls) -> List[List[RunningCall]]:
    """入参相同的几份,每组按本次调用已执行从长到短排(启动早的在前,只是给判断依据,不替应用侧选)。"""
    groups: Dict[str, List[RunningCall]] = {}
    for c in calls:
        groups.setdefault(args_key(c.args), []).append(c)
    return [sorted(g, key=lambda c: -c.call_sec) for g in groups.values() if len(g) > 1]


def _who(c: RunningCall) -> str:
    return "pid %s / sessionid %s（本次调用已执行 %d 秒）" % (c.pid, c.sessionid, c.call_sec)


def _stop_steps(calls) -> List[str]:
    """入参相同的几份(可能被重复拉起):先暂停自动重试 → 按依据判断保留哪份 → 数据安全 → 防复发,整条需人工执行。
    与 lockwait 同一口径(common/reentry_guard.stop_text);每份写出 pid、sessionid 与已执行多久,当「进度」的依据。"""
    groups = _dup_groups(calls)
    if not groups:
        return []
    who = "；".join("、".join(_who(c) for c in g[:MAX_ROWS_SHOWN]) for g in groups)
    return ["- 入参相同的几份的" + stop_text(who, indent="  ")]


def _stop_brief(calls) -> str:
    who = ";".join("、".join("pid %s 已执行 %d 秒" % (c.pid, c.call_sec) for c in g[:MAX_ROWS_SHOWN])
                   for g in _dup_groups(calls))
    return STOP_BRIEF % who if who else ""


def sessions_markdown(rt: Runtime) -> List[str]:
    if not rt.sessions_ok:
        return ["- 此刻在执行这个过程的会话:这次没取到(%s),不能据此说没有会话在跑。" % (rt.sessions_reason or "原因未知")]
    if not rt.calls:
        return ["- 此刻在执行这个过程的会话:没有(会话快照只看此刻;已经跑完的那次看语句统计与执行历史)。"]
    lines = ["", "### 此刻在执行这个过程的会话(%d 个)" % len(rt.calls), "", _CALL_HEAD, "|" + "---|" * 10]
    lines += [_call_row(c) for c in rt.calls[:MAX_ROWS_SHOWN]]
    if len(rt.calls) > MAX_ROWS_SHOWN:
        lines.append("\n(另有 %d 个未列出)" % (len(rt.calls) - MAX_ROWS_SHOWN))
    return lines + [""] + _call_notes(rt.calls)


def _num(text: str) -> Optional[float]:
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _call_total(rt: Runtime) -> Optional[float]:
    """过程本身(CALL)的累计总耗时(秒),加上此刻还在跑的几份已执行的时间(它们里面的语句已经记进统计,
    CALL 那一行要等跑完才记);语句统计里没有 CALL 那一行时为 None。"""
    vals = [v for v in (_num(c.total_sec) for c in rt.call_stats) if v is not None]
    if not vals:
        return None
    return sum(vals) + sum(_num(str(c.call_sec)) or 0 for c in rt.calls)


def beyond_call(rt: Runtime) -> List[StmtStat]:
    """累计总耗时超过过程本身累计总耗时的语句:同样正文别处也在执行,这一行的大部分不是本过程的。"""
    total = _call_total(rt)
    if total is None:
        return []
    return [s for s in rt.stmts if (_num(s.total_sec) or 0) > total]


def slowest_per_run(rt: Runtime) -> Optional[StmtStat]:
    """单次平均耗时最高的一条(出问题时通常是它变慢了;累计总耗时会被高频的短语句占住)。"""
    ranked = [s for s in rt.stmts if _num(s.avg_ms) is not None]
    return max(ranked, key=lambda s: _num(s.avg_ms)) if ranked else None


def slow_statement(rt: Runtime) -> Optional[StmtStat]:
    """单次平均达到慢语句门槛的那条;都不到门槛时为 None(耗时在执行次数上)。"""
    slow = slowest_per_run(rt)
    return slow if slow is not None and (_num(slow.avg_ms) or 0) >= SLOW_STMT_MS else None


def split_pct(s: StmtStat) -> Optional[tuple]:
    """(CPU, 数据 IO, 其他) 占总耗时的百分比;其他 = 总耗时减去 CPU 与数据 IO,是推算值:可能是锁等待,
    也可能是临时文件读写、网络与客户端等待等,要用 gaussdb-lockwait 核实,不当成实测的锁等待占比。"""
    total, cpu, io = _num(s.total_sec), _num(s.cpu_sec), _num(s.io_sec)
    if total is None or cpu is None or io is None or total < MIN_SPLIT_SEC:
        return None
    c, i = min(100.0, cpu * 100 / total), min(100.0, io * 100 / total)
    return round(c), round(i), round(max(0.0, 100 - c - i))


def wait_heavy(rt: Runtime) -> List[StmtStat]:
    """多在等待的语句;累计值超过过程本身的(多半是别处的执行)不算,那不是本过程在等。"""
    elsewhere = {id(s) for s in beyond_call(rt)}
    return [s for s in rt.stmts
            if id(s) not in elsewhere and (split_pct(s) or (0, 0, 0))[2] >= WAIT_HEAVY_PCT]


def lock_check_due(rt: Optional[Runtime]) -> bool:
    """此刻有会话在执行这个过程,且有语句多在等待(推算值):下一步先查锁等待(proc_next_steps 的编号 0)。"""
    return bool(rt is not None and rt.sessions_ok and rt.calls and wait_heavy(rt))


def _lines_of(stmts) -> str:
    return "、".join(dict.fromkeys(str(s.line) for s in stmts))   # 同一行可能有几条 SQL_ID,行号只写一次


def _stmt_row(s) -> str:
    pct = split_pct(s)
    cells = (str(s.line), s.sql_id, s.calls, s.total_sec, s.avg_ms, "%d / %d / %d" % pct if pct else "-", s.query)
    return "| " + " | ".join(_cell(x) for x in cells) + " |"


def statements_markdown(rt: Runtime) -> List[str]:
    if not rt.statements_ok:
        return ["- 过程里各条语句的累计耗时:这次没取到语句统计(%s),按下面的下一步查。" % (rt.statements_reason or "原因未知")]
    lines: List[str] = []
    for c in rt.call_stats[:3]:
        lines.append("- 过程本身(CALL)在语句统计里:SQL_ID %s,累计 %s 次、总耗时 %s 秒、平均 %s 毫秒(自统计重置以来)。"
                     % (c.sql_id, c.calls, c.total_sec, c.avg_ms))
    if not rt.stmts:
        return lines + ["- 语句统计按总耗时的前 %d 条里没有对上过程里的语句:可能是过程里的语句没有单独进语句统计"
                        "(只记顶层语句时如此,需运维确认嵌套语句的统计口径),也可能不在这前 %d 条里。按下面的下一步查。"
                        % (rt.statements_scanned, rt.statements_scanned)] + ([_callee_note(rt)] if rt.callees else [])
    lines += ["", "### 过程里的语句在语句统计里的累计耗时(自统计重置以来,按总耗时排)", "", _STMT_HEAD, "|" + "---|" * 7]
    lines += [_stmt_row(s) for s in rt.stmts[:MAX_ROWS_SHOWN]]
    lines.append("")
    slow, fastest_top = slow_statement(rt), slowest_per_run(rt)
    if slow is not None:
        lines.append("- 单次平均耗时最高的是源码第 %d 行(SQL_ID %s,平均 %s 毫秒、%s 次):过程变慢时先看它"
                     "(下一步第 2 步的 sqltune 命令,`<sql_id>` 换成 %s);累计总耗时排在前面的常是循环里高频、单次很快的语句。"
                     % (slow.line, slow.sql_id, slow.avg_ms, slow.calls, slow.sql_id))
    elif fastest_top is not None:
        lines.append("- 对上的语句单次都不慢(平均最高 %s 毫秒):耗时在执行次数上 —— 循环里逐行执行时看执行次数与累计总耗时。"
                     % fastest_top.avg_ms)
    for w in wait_heavy(rt)[:3]:
        lines.append("- 源码第 %d 行(SQL_ID %s)有 %d%% 的时间花在等待上(不在 CPU、也不在数据 IO 上,总耗时减两项推算,"
                     "不是实测的锁等待):可能在等锁,也可能是临时文件读写、网络或客户端等待。是不是在等锁、等谁,"
                     "用 gaussdb-lockwait 核实;哪段时间开始的用 sqltune 的 ## Trend 看。%s"
                     % (w.line, w.sql_id, split_pct(w)[2], _inner_note(rt, w.line)))
    over = beyond_call(rt)
    if over:
        lines.append("- 源码第 %s 行的累计总耗时超过了过程本身(CALL)的累计总耗时%s:"
                     "同样正文的语句别处也在执行,这几行的大部分不是本过程的,不能当成本过程的耗时。"
                     % (_lines_of(over), "(含此刻还在跑的几份已执行的时间)" if rt.calls else ""))
    lines += ["- 累计值不分哪一次调用:出问题那一次各条语句花了多少、计划变没变,按 SQL_ID 用下一步第 2 步看 ## Trend 与 ## Plan Changes。",
              "- 同样正文的语句别处(其他过程、应用)也在执行时,语句统计里是同一行,累计值算在一起。",
              _callee_note(rt)]
    return lines


def _inner(rt: Runtime, line: int) -> tuple:
    return next((names for ln, names in rt.stmt_callees if ln == line), ())


def _inner_note(rt: Runtime, line: int) -> str:
    """这条语句里又调用了过程外的函数:它的耗时(含等待)有一部分是函数里面的语句花的,点出来,别只盯着这条语句本身。"""
    names = _inner(rt, line)
    if not names:
        return ""
    return ("这条语句里调用了 %s:函数里面语句的执行与等待也算在这条语句的耗时里。常见的几种:函数里每次更新同一行"
            "(计数器、取号),几份并发时在那一行上排队;写同一个热点块;函数里有慢查询;调外部接口或休眠。"
            "对它再跑一次本技能看源码,对上是哪一种;是不是在等锁、等谁,用 gaussdb-lockwait 核实。"
            % "、".join("`%s`" % n for n in names))


def _callee_note(rt: Runtime) -> str:
    if not rt.callees:
        return "- 过程调用的其他函数 / 过程里的语句不在这张表里(源码不在本过程里),对它们的名字再跑一次本技能。"
    where = "".join("(第 %d 行那条语句里调用了 %s)" % (ln, "、".join("`%s`" % n for n in names))
                    for ln, names in rt.stmt_callees)
    return ("- 过程里调用了 %s%s:它们里面的语句不在这张表里(源码不在本过程里),对它们的名字再跑一次本技能。"
            % ("、".join("`%s`" % c for c in rt.callees), where))


def markdown(rt: Runtime) -> str:
    return "\n".join(sessions_markdown(rt) + statements_markdown(rt)) + "\n"


def as_json(rt: Runtime) -> dict:
    return {
        "running_calls": [asdict(c) for c in rt.calls] if rt.sessions_ok else None,
        "running_calls_unavailable": rt.sessions_reason or None,
        "call_stats": [asdict(c) for c in rt.call_stats],
        "statements": [asdict(s) for s in rt.stmts] if rt.statements_ok else None,
        "statements_unavailable": rt.statements_reason or None,
        "statements_scanned": rt.statements_scanned,
        "callees": list(rt.callees),
        "statement_callees": [{"line": ln, "callees": list(names)} for ln, names in rt.stmt_callees],
    }


def _wait_brief(rt: Runtime, named: Optional[StmtStat], inner_tail: bool = True) -> str:
    """摘要里多在等待的那条:先说花在等待上,再说推算口径与可能的种类;刚点过名的那条用「其中」,省摘要字节。
    inner_tail=False 时不带「含语句里调用的 …」半句(摘要超上限时先丢它,全文里照样有)。"""
    heavy = wait_heavy(rt)
    if not heavy:
        return ""
    w, inner = heavy[0], _inner(rt, heavy[0].line)
    head = ",其中" if w is named else ";第 %d 行 SQL_ID %s 有" % (w.line, w.sql_id)
    tail = ",含语句里调用的 %s 里面的执行与等待" % "、".join("`%s`" % n for n in inner) if inner and inner_tail else ""
    return "%s %d%% 的时间花在等待上(不在 CPU / 数据 IO 上,推算值,可能在等锁,用 gaussdb-lockwait 核实)%s" % (
        head, split_pct(w)[2], tail)


def brief(rt: Runtime, inner_tail: bool = True) -> str:
    """摘要里的一两行(proctune --summary 只出 ≤2 KB,完整表格在落盘的全文里)。
    inner_tail=False:不带语句里调用函数那半句,给摘要超上限时降级用。"""
    if not rt.sessions_ok:
        ses = "此刻在执行这个过程的会话:没取到(%s)" % (rt.sessions_reason or "原因未知")
    elif not rt.calls:
        ses = "此刻在执行这个过程的会话:没有"
    else:
        same = sum(_same_args(rt.calls).values())
        ses = "此刻在执行这个过程的会话:%d 个%s(pid %s)" % (
            len(rt.calls), ",其中 %d 份入参相同、可能被重复拉起" % same if same else "",
            "、".join(c.pid for c in rt.calls[:MAX_ROWS_SHOWN]))
        stop = _stop_brief(rt.calls)
        if stop:
            ses += ";" + stop
        if _needs_guard(rt.calls):
            ses += ";" + REENTRY_GUARD_BRIEF
    if not rt.statements_ok:
        st = "过程里各条语句的累计耗时:没取到语句统计(%s)" % (rt.statements_reason or "原因未知")
    elif not rt.stmts:
        st = "过程里的语句在语句统计按总耗时的前 %d 条里没有对上" % rt.statements_scanned
    else:
        st = "过程里的语句对上语句统计 %d 条(自统计重置以来)" % len(rt.stmts)
        slow, top = slow_statement(rt), rt.stmts[0]
        if slow is not None:
            st += ";单次平均最高的是源码第 %d 行 SQL_ID %s(平均 %s 毫秒、%s 次)" % (
                slow.line, slow.sql_id, slow.avg_ms, slow.calls)
        elif slowest_per_run(rt) is not None:
            st += ";单次都不慢(平均最高 %s 毫秒),耗时在执行次数上" % slowest_per_run(rt).avg_ms
        if top is not slow:
            st += ";累计总耗时最高的是第 %d 行 SQL_ID %s(总 %s 秒、%s 次)" % (top.line, top.sql_id, top.total_sec, top.calls)
        st += _wait_brief(rt, top, inner_tail)   # top 前面一定点过名(累计最高,或就是单次最慢那条)
        over = beyond_call(rt)
        if over:
            st += ";第 %s 行的累计总耗时超过过程本身,多半含别处的执行" % _lines_of(over)
    return "- %s。\n- %s。\n" % (ses, st)
