"""首诊收不住(证据不足)时,按所问现象给出可直接执行的 diagnose.py record 命令。

原来首诊历史覆盖不到所问时段就打印「采证到此结束」,模型只能交兜底句;技能其实测得到(连接数、内存各层、
时段内的语句增量),只是进不了台账。这里按现象挑 1–3 条 record 命令:技能由 record 执行,数字记进台账,
模型照抄命令即可,不用自己转述数字。

只列既在 record 白名单、又有转换规则的技能;命令里只有所问时段和通用参数,不点名任何对象。
"""
from __future__ import annotations

import datetime as _dt
import re
import shlex
from dataclasses import dataclass
from typing import Mapping, Optional, Sequence, Tuple

from .. import timewin

MAX_COMMANDS = 3
MEMORY, CONN, LOCK = "memory", "conn", "lock"
_SYMPTOM_RE = (
    (MEMORY, re.compile(r"内存|memory|\bOOM\b|out of memory", re.I)),
    (CONN, re.compile(r"连接|connection|too many clients|会话数|连不上", re.I)),
    (LOCK, re.compile(r"锁|lock|阻塞|block", re.I)),
)
HEALTH, MEMANALYZE, TOPSQL = "gaussdb-health", "gaussdb-memanalyze", "gaussdb-topsql"
# 技能读数与所问现象是否对题(record 挑潜在根因落点用):按维度名与指标名判,认不出现象的归为慢 / 负载
_TOPIC_RE = {
    MEMORY: re.compile(r"内存|memory|\bmem", re.I),
    CONN: re.compile(r"连接|connection|会话|session", re.I),
    LOCK: re.compile(r"锁|lock|阻塞|block|等待|wait", re.I),
}
_LOAD_RE = re.compile(r"SQL|DB.?time|负载|load|活跃|active|等待|wait|CPU|\bIO\b|耗时|慢|统计|估算|计划|ANALYZE", re.I)
_SKILL_TOPIC = {MEMANALYZE: MEMORY}          # 专题技能:所问正是它的专题时,它的发现都对题


@dataclass(frozen=True)
class Suggestion:
    skill_argv: Tuple[str, ...]          # record -- 之后的部分:技能名与参数
    why: str                             # 这条能补什么(一句话)

    @property
    def skill(self) -> str:
        return self.skill_argv[0]


def symptoms(query_text: str) -> Tuple[str, ...]:
    """所问现象(按问题原文);认不出的归为一般的慢 / 负载问题(空元组)。"""
    return tuple(name for name, pattern in _SYMPTOM_RE if pattern.search(query_text or ""))


def on_topic(query_text: str, skill: str, text: str) -> bool:
    """一条读数(维度名 + 指标名)与所问现象是否对题。容量、静态配置这类读数对不上任何现象。"""
    found = symptoms(query_text)
    if _SKILL_TOPIC.get(skill) in found:
        return True
    patterns = [_TOPIC_RE[name] for name in found] or [_LOAD_RE]
    return any(p.search(text or "") for p in patterns)


def _minute(text: str, *, ceil: bool) -> str:
    moment = timewin.parse_time(str(text)[:19], "时间")
    if ceil and (moment.second or moment.microsecond):
        moment = moment.replace(second=0, microsecond=0) + _dt.timedelta(minutes=1)
    return moment.strftime("%Y-%m-%d %H:%M")


def window_of(eval_window: Mapping) -> Optional[Tuple[str, str]]:
    """首诊评估的时段 → 技能 --from/--to 的写法(到分钟,终点向上取整);不是时段模式或时间看不懂返回 None。"""
    if (eval_window or {}).get("mode") != "window":
        return None
    try:
        return _minute(eval_window.get("begin", ""), ceil=False), _minute(eval_window.get("end", ""), ceil=True)
    except ValueError:
        return None                       # 按快照编号评估的时段:技能不认编号,改按此刻给命令


def _span(win: Tuple[str, str]) -> Tuple[str, ...]:
    return ("--from", win[0], "--to", win[1])


def _window_plan(found: Sequence[str], win: Tuple[str, str]) -> Tuple[Suggestion, ...]:
    plan = []
    if MEMORY in found:
        plan.append(Suggestion((MEMANALYZE, "history", *_span(win)), "所问时段的内存各层与按内存排的语句"))
    plan.append(Suggestion((HEALTH, *_span(win)), "所问时段的连接、会话、等待、慢语句等体检读数"))
    plan.append(Suggestion((TOPSQL, *_span(win)), "所问时段内各语句的增量排行"))
    return tuple(plan)


def _now_plan(found: Sequence[str]) -> Tuple[Suggestion, ...]:
    plan = []
    if MEMORY in found:
        plan.append(Suggestion((MEMANALYZE, "snapshot"), "此刻的内存各层与占内存最多的会话、语句"))
    if CONN in found:
        plan.append(Suggestion((HEALTH, "--include", "overview,conn"), "此刻的连接数、上限与按状态的会话数"))
    if LOCK in found:
        plan.append(Suggestion((HEALTH, "--include", "locks"), "此刻的锁等待与阻塞链"))
    plan.append(Suggestion((HEALTH,), "此刻的整体体检读数"))
    return tuple(plan)


def suggestions(query_text: str, eval_window: Mapping, available: Sequence[str]) -> Tuple[Suggestion, ...]:
    """按现象挑 record 命令:只留 available(白名单且有转换规则)里的技能,去重,最多 MAX_COMMANDS 条。"""
    found = symptoms(query_text)
    win = window_of(eval_window)
    plan = _window_plan(found, win) if win else _now_plan(found)
    usable = set(available)
    picked, seen = [], set()
    for sug in plan:
        if sug.skill in usable and sug.skill_argv not in seen:
            picked.append(sug)
            seen.add(sug.skill_argv)
    return tuple(picked[:MAX_COMMANDS])


def command(sug: Suggestion, entry: str, ledger_path: str, session_handle: str = "") -> str:
    """照抄即可执行的 record 命令(参数按 shell 规则加引号)。entry 是 diagnose.py 的调用前缀。"""
    session = " --session %s" % session_handle if session_handle else ""
    tail = " ".join(shlex.quote(word) for word in sug.skill_argv)
    return "%s record%s --ledger %s -- %s" % (entry, session, ledger_path or "<本次台账>", tail)


def available_skills() -> Tuple[str, ...]:
    """record 现在能用的技能;转换规则加载不了就当没有(首诊照旧,不因此失败)。"""
    try:
        from .. import skillrecord
        from ..evidence import skillrec
        return tuple(skillrec.recordable(skillrecord.supported()))
    except (ImportError, AttributeError):
        return ()
