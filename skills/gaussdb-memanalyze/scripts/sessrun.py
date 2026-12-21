"""占内存的活跃会话:这条语句已经跑了多久、下一步看什么、要立即释放内存时怎么处置(1.6.2)。

缘由(试跑发现):snapshot 已经定位到占内存最多的会话、语句和算子,但 L3 / L5 只给 sessid(时间戳.线程号),
没有 pid,也没有这条语句开始的时刻 —— 回答说不出「已经跑了多久」,处置只能写成「盯着走势、逼近上限再断开」,
落不到具体动作上。这里:
  · 对内存最高的几个 active 会话,按 pid 取 query_start(白名单已有的 explain.session_by_pid,经 common.kernel_funcs),
    与数据库此刻的钟点(common.windata.clock)相减得已运行时长 —— 不用本机时钟;不新增、不修改白名单 SQL。
    线程池下 pid 会被复用:取回的语句和 pg_stat_activity 里这个会话的语句对不上时不给时长,不猜。
  · 会话 active 且此刻内存过阈值时给两句:下一步用 gaussdb-explain 的 --pid 看它此刻的执行计划(语句是过程调用时改为
    用 gaussdb-procinfo 取过程体);
    要立即释放内存时,由 DBA 人工取消这条语句(带 pid 与 sessionid,两个号同时对上),只读语句取消不改数据,
    取消后仍不退出再断开会话。按红线不写语句,只写要做的事和参数;本工具只读,不执行这些操作。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from dataclasses import dataclass
from typing import Dict, Iterable, Mapping, Optional

from common import access, jobstop, kernel_funcs, windata

LOOKUPS = 5                 # 最多查几个 active 会话的语句开始时刻(每个一次调用)
CANCEL_GRACE = "1 分钟"     # 取消后等多久仍不退出才断开会话
_MATCH_CHARS = 64           # 核对「取回的语句就是这个会话的语句」时比较的前缀长度
_UNITS = ((86400, "天"), (3600, "小时"), (60, "分"), (1, "秒"))
_READ_ONLY = re.compile(r"^\s*(?:select|with)\b", re.I)
_WRITES = re.compile(r"\b(?:insert|update|delete|merge|into|for\s+(?:update|share))\b", re.I)


@dataclass(frozen=True)
class Run:
    query_start: str                  # pg_stat_activity.query_start 原样(只取到秒显示)
    running_s: Optional[int]          # 数据库此刻 − query_start;取不到 / 为负时 None


def is_active(info: Mapping) -> bool:
    return str(info.get("state") or "").strip().lower() == "active"


def pick_pids(infos: Iterable[Mapping], limit: int = LOOKUPS) -> tuple:
    """按给定顺序(内存从高到低)挑 active 会话的 pid,去重,最多 limit 个(纯函数)。"""
    out: tuple = ()
    for info in infos:
        pid = str(info.get("pid") or "")
        if is_active(info) and pid and pid not in out and len(out) < limit:
            out = out + (pid,)
    return out


def _norm(sql) -> str:
    return " ".join(str(sql or "").split())[:_MATCH_CHARS].lower()


def elapsed(query_start, db_now) -> Optional[int]:
    """两边都按实例时区的墙上时间(前 19 位)相减;任一取不到或为负时 None。"""
    start = windata.parse_ts(query_start)
    if start is None or db_now is None:
        return None
    secs = (db_now - start).total_seconds()
    return int(secs) if secs >= 0 else None


def lookup(runner, pids, queries: Mapping[str, str]) -> Dict[str, Run]:
    """pid → Run。queries 是 pid → pg_stat_activity 里的语句,用来核对取回的是同一个会话。取不到的 pid 不出现。"""
    if not pids:
        return {}
    ck = windata.clock(runner, with_stats_reset=False)
    out: Dict[str, Run] = {}
    for pid in pids:
        try:
            s = kernel_funcs.session_by_pid(runner, pid)
        except (access.QueryError, access.AccessError, ValueError):
            continue
        if s is None or not str(s.query_start or "").strip():
            continue
        if _norm(queries.get(pid)) and _norm(s.query) != _norm(queries.get(pid)):
            continue                  # pid 已经换了会话 / 语句:不拿别人的开始时刻
        out = {**out, pid: Run(str(s.query_start).strip(), elapsed(s.query_start, ck.db_now if ck else None))}
    return out


def attach(activity: Mapping[str, dict], runs: Mapping[str, Run]) -> dict:
    """返回新的 activity:pid 在 runs 里的行带上 query_start / running_s(不改原字典)。"""
    def _with(info: dict) -> dict:
        run = runs.get(str(info.get("pid") or ""))
        return info if run is None else dict(info, query_start=run.query_start, running_s=run.running_s)
    return {k: _with(v) for k, v in activity.items()}


def span_text(seconds: int) -> str:
    rest, parts = max(0, int(seconds)), []
    for size, unit in _UNITS:
        n, rest = divmod(rest, size)
        if n:
            parts.append("%d %s" % (n, unit))
    return " ".join(parts) or "0 秒"


def running_cell(info: Mapping) -> str:
    """表格里的「已运行」:「1 小时 2 分（自 YYYY-MM-DD HH:MM:SS）」;没查到为「—」。"""
    secs, start = info.get("running_s"), str(info.get("query_start") or "")[:19]
    if secs is None:
        return "—"
    return "%s（自 %s）" % (span_text(secs), start) if start else span_text(secs)


def ids_text(info: Mapping) -> str:
    """「pid N、sessionid M」;取不到的号不写。"""
    parts = [("pid %s" % info["pid"]) if info.get("pid") else "",
             ("sessionid %s" % info["sessionid"]) if info.get("sessionid") else ""]
    return "、".join(p for p in parts if p)


def run_clause(info: Mapping) -> str:
    """证据里的一句:「，这条语句已运行 X（自 …）」;没查到为空串。"""
    return "" if info.get("running_s") is None else "，这条语句已运行 %s" % running_cell(info)


def read_only(query) -> bool:
    q = str(query or "")
    return bool(_READ_ONLY.match(q)) and not _WRITES.search(q)


# 没看运行态计划之前,算子为什么这么走只能是推测(v1.6.2,2026-12-10):答复曾把对算子选择、建哈希表一侧的推测
# 写成已确认的原因,而那一轮并没有取运行态计划。
PLAN_PENDING = ("为什么走这个算子、哪一侧建了哈希表、行数估计偏没偏，都以运行态计划为准；"
                "没看到运行态计划之前只写「待看运行态计划确认」，不写成已确认的原因。")


# 会话语句是过程调用(CALL / EXEC / SELECT 模式.过程(…))时,内存落在过程体里(SPI 上下文),CALL 本身没有执行计划:
# 下一步改成取过程体(v1.7.3 rc6:原来一律指向 explain --pid,模型照做后取不到计划,也没去看过程体)。
PROC_STEP = ("下一步：这个会话执行的是过程调用，CALL 本身没有执行计划，内存落在过程体里；用 gaussdb-procinfo %s 取过程体，"
             "看循环、循环里的异常处理分支（捕获后不抛出、接着循环）与集合 / 大对象在循环中的累积。")


def next_step(info: Mapping) -> str:
    pid = str(info.get("pid") or "")
    if not pid or not is_active(info):
        return ""
    proc = jobstop.called_proc(info.get("query"))
    if proc:
        return PROC_STEP % proc
    return ("下一步：用 gaussdb-explain 的 --pid %s 看它此刻的执行计划，确认内存落在哪个算子上。" % pid) + PLAN_PENDING



def disposal(info: Mapping) -> str:
    """要立即释放内存时的处置(需人工执行);会话不是 active 或没有 pid 时为空串。"""
    if not info.get("pid") or not is_active(info):
        return ""
    pooled = info.get("sessionid") and str(info.get("sessionid")) != str(info.get("pid"))   # 线程池:两个号不同
    ids = ids_text(info) + ("，两个号要同时对上，线程池下 pid 会被复用" if pooled else "")
    owner = " %s 的负责人" % info["application_name"] if info.get("application_name") else "应用负责人"
    effect = ("该语句只读，取消不改数据，只是这次执行的结果作废" if read_only(info.get("query"))
              else "取消后该语句已做的修改随之撤销，先确认业务能接受")
    if jobstop.is_job_session(info.get("application_name")):   # 定时作业:先停作业、再取消,两步都要做(v1.7.3)
        return ("%s；%s；取消后 %s内会话仍未退出，再由 DBA 人工断开该会话。%s本工具只读，不执行这些操作。"
                % (jobstop.steps_text(ids, info.get("query"), info.get("job_id")), effect, CANCEL_GRACE,
                   jobstop.VERIFY))
    return ("需要立即释放内存时，请%s确认这次执行可以中断后，由 DBA 人工取消该会话正在执行的语句（%s）："
            "%s；取消后 %s内会话仍未退出，再由 DBA 人工断开该会话。本工具只读，不执行这些操作。"
            % (owner, ids, effect, CANCEL_GRACE))
