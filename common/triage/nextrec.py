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
from typing import Any, List, Mapping, Optional, Sequence, Tuple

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


XID_ERROR = re.compile(r"can['’]t fit xid into page|事务号(?:回收|回卷|冻结|跨度)", re.I)


def suggestions(query_text: str, eval_window: Mapping, available: Sequence[str]) -> Tuple[Suggestion, ...]:
    """按现象挑 record 命令:只留 available(白名单且有转换规则)里的技能,去重,最多 MAX_COMMANDS 条。"""
    from ..evidence import catalog_focus
    found = symptoms(query_text)
    win = window_of(eval_window)
    plan = _window_plan(found, win) if win else _now_plan(found)
    if not win and CONN in found and re.search(r"挂着|积压|挂起|不动|没提交|未提交|事务中空闲|idle in transaction", query_text, re.I):
        plan = tuple(Suggestion((HEALTH, "--include", "overview,conn,xact"), "区分空闲连接与未结束事务，按语句核对会话分组")
                     if item.skill_argv == (HEALTH, "--include", "overview,conn") else item for item in plan)
    if not win and catalog_focus.topic(query_text or ""):
        return ((Suggestion(("gaussdb-changes", "--hours", "24"), "对齐最近一天的实例启动时间、对象创建和修改时间"),)
                if "gaussdb-changes" in available else ())
    if not win and XID_ERROR.search(query_text or ""):
        plan = (Suggestion(("gaussdb-vacuum",), "核对事务号跨度、复制槽与现场回收水位"), *plan)
    if win:
        from . import hist_xact
        if hist_xact.requested(query_text or ""):
            limit_s = hist_xact.seconds(query_text)
            request = Suggestion((HEALTH, *_span(win), "--xact-seconds", str(limit_s)),
                                 "按所问时段与时长阈值核对历史事务采样")
            plan = (request,) + tuple(s for s in plan if s.skill != HEALTH)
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

# ---------------------------------------------------------------- 参数变化没取数时点名补取(v1.7.3 rc8)
# 起因(通用):首诊的变更概况只有给了快照区间才比两次快照间的参数差异(changes.collect_changes),没给时回包只写
# 「GUC 参数变化未取数」,没有下一步,模型也就不去取;参数「前一晚被改了」只看此刻的参数值看不出来。
# gaussdb-changes 没给快照区间时会自己挑最近一次快照和回溯若干小时前的一次来比(changes.auto_diff_range)。
# 所以:问题里拿平时 / 之前作对照(或说没发版、没改过),而参数差异没取到时,给一条照抄即可执行的 record 命令补取。
# 不点名任何参数,也不在首诊里多取数(首诊耗时不变)。提示与白名单检索提示一样放在提交块之前、不计入首诊摘要的
# 字节上限(diagnose.py triage):首诊摘要大多已用满上限,放进摘要会挤掉知识库前置与实测行,或者自己被裁掉。
GUC_SKILL = "gaussdb-changes"
GUC_COUNT_NAME = "GUC 参数变化"         # changes.ChangesReport.count 的名字:没取数时返回 None
GUC_HINT = "参数变化本次没有取数（首诊不比快照间的参数差异）；问题拿平时作对照，要排除参数被改过，照抄执行下面这条补取近期参数变化："
# 拿平时 / 之前作对照,或说没发版、没改过:这时「参数有没有被改过」是要排除的一项
_BASELINE = re.compile(r"平时|平常|往常|以往|以前|之前|昨天|前天|上周|上次|同一时间|同期|"
                       r"没(?:有)?(?:发版|上线|改过|变更|动过)|未(?:发版|上线|变更)")


def asks_against_baseline(query_text: str) -> bool:
    """问题里有没有拿平时 / 之前作对照的说法。"""
    return bool(_BASELINE.search(str(query_text or "")))


def guc_unmeasured(changes: Any) -> bool:
    """变更概况取了、但参数差异没取数。"""
    return changes is not None and changes.count(GUC_COUNT_NAME) is None


def guc_lines(pack: Any, entry: str, session_handle: str = "", ledger_path: str = "",
              available: Sequence[str] = ()) -> List[str]:
    """回包里补取参数变化的提示与命令;参数差异已取到、问题没有对照的说法、或 record 用不了该技能时为空。"""
    if not (guc_unmeasured(getattr(pack, "changes", None)) and asks_against_baseline(getattr(pack, "query_text", ""))):
        return []
    if GUC_SKILL not in (available or available_skills()):
        return []
    sug = Suggestion((GUC_SKILL,), "近期参数变化")
    return [GUC_HINT, command(sug, entry, ledger_path, session_handle)]


def guc_tail(pack: Any, entry: str, session_handle: str = "", ledger_path: str = "",
             available: Sequence[str] = ()) -> str:
    """接在提交块之前的那一段(以换行结尾);没有提示时空串。"""
    got = guc_lines(pack, entry, session_handle, ledger_path, available)
    return "\n".join(got) + "\n" if got else ""


# ---------------------------------------------------------------- 参数变化的区间没缩成时接着缩(v1.7.3 rc10)
# gaussdb-changes 会把参数差异缩到相邻两次快照(triage/guc_narrow.py);查询次数或时长到上限时只缩了一部分,记账摘要里
# 写「可再比 WDR 快照 A → B」(skillrecord/changes.py)。区间宽到盖住变更前后的读数时段,先后就定不了,所以 record 回包给
# 照抄即可执行的命令,照这一段再取一次接着缩。不点名参数;record 用不了该技能时不给。
NARROW_HINT = "参数变化的时间区间还没缩到相邻两次快照；要对变更前后的先后，照抄执行下面这条接着缩："


def narrow_pairs(items: Sequence[Any]) -> List[Tuple[str, str]]:
    """本次记下的参数差异里「可再比」的快照段(去重保序)。"""
    from ..skillrecord import changes as change_record

    out: List[Tuple[str, str]] = []
    for it in items:
        if getattr(it, "category", "") != change_record.CAT_GUC:
            continue
        found = change_record.LEFT_RE.search(str(getattr(it, "summary", "") or ""))
        if found and found.groups() not in out:
            out.append(found.groups())
    return out


def narrow_lines(items: Sequence[Any], entry: str, session_handle: str = "", ledger_path: str = "",
                 available: Sequence[str] = ()) -> List[str]:
    """提示一行 + 每段一条 record 命令(最多 MAX_COMMANDS 条);没有可再比的段、没给入口或 record 用不了该技能时为空。"""
    pairs = narrow_pairs(items) if entry else []
    if not pairs or GUC_SKILL not in (available or available_skills()):
        return []
    sugs = [Suggestion((GUC_SKILL, "--begin-snap", begin, "--end-snap", end), "参数变化的时间区间")
            for begin, end in pairs[:MAX_COMMANDS]]
    return [NARROW_HINT] + [command(sug, entry, ledger_path, session_handle) for sug in sugs]


def record_source(item):
    """来源可在技能名后附模式、排序及子命令。只匹配第一个完整词。"""
    return str(getattr(item, "source", "") or "").partition(" ")[0]


def hot_sql_id(added, items):
    """同一批榜单中有高频短语句作对照时，返回唯一的 CPU 最高语句。"""
    metrics = {}
    for it in added:
        if (record_source(it) != "record:gaussdb-topsql" or not it.confirmed or
                it.metric not in ("cpu_sec", "calls") or len(it.objects) != 1 or
                not re.fullmatch(r"[0-9]{1,20}", it.objects[0]) or
                type(it.value) not in (int, float) or it.value <= 0):
            continue
        metrics.setdefault(it.objects[0], {})[it.metric] = it.value
    rows = {k: v for k, v in metrics.items() if len(v) == 2}
    if len(rows) < 2:
        return ""
    sid = max(rows, key=lambda k: rows[k]["cpu_sec"])
    if sum(v["cpu_sec"] == rows[sid]["cpu_sec"] for v in rows.values()) != 1:
        return ""
    if not any(v["calls"] >= 10 * rows[sid]["calls"] and v["cpu_sec"] >= .1 * rows[sid]["cpu_sec"]
               for v in rows.values()):
        return ""
    if any(record_source(it) in ("record:gaussdb-sqltune", "record:gaussdb-explain")
           and sid in it.objects for it in items):
        return ""
    return sid


def call_lines(added, items, entry, session_handle, ledger_path, available):
    """本批榜内另有高频短语句时先查 CPU 最高者的计划。调用量悬殊只是取证线索。"""
    if not entry or "gaussdb-sqltune" not in available:
        return []
    sid = hot_sql_id(added, items)
    if not sid:
        return []
    sug = Suggestion(("gaussdb-sqltune", sid), "核对高 CPU 语句的计划条件")
    lines = ["同批高 CPU 语句的调用次数相差一个数量级以上。先查 CPU 最高者的计划条件，"
             "若有自定义函数，用 procinfo 核对定义及调用位置。区分外层和嵌套统计，不能只凭次数认定逐行调用或相加计费。",
             command(sug, entry, ledger_path, session_handle)]
    if "gaussdb-procinfo" in available:
        for it in added:
            if (record_source(it) != "record:gaussdb-topsql" or not it.confirmed or it.metric != "cpu_sec"
                    or tuple(it.objects) != (sid,)):
                continue
            hit = re.search(r"（谓词函数候选=([a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*)）$", str(it.summary))
            if hit and not any(record_source(x) == "record:gaussdb-procinfo" and hit[1] in x.objects for x in items):
                fn = Suggestion(("gaussdb-procinfo", hit[1]), "核对过滤条件里的函数定义")
                lines += ["同一批次核对以下函数的属性和调用量，再对照同一时段的参数变化和历史耗时。",
                          command(fn, entry, ledger_path, session_handle)]
                break
    return lines
