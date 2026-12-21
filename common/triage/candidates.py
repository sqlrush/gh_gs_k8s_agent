"""从同一次台账的已核实记录分组，选择键就是该原因的直接证据编号。"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, time, timedelta
from pathlib import Path

from ..kb import types as kbtypes
from ..skillrecord import analyze_moment
from ..sqlqualify import comparison_tokens
from ..timeline import TZ_SHANGHAI, parse_ts
from .dispatch import explicit_select
from . import autonomous, conn_mix, cpu_rank, lock_dup, lock_hot, parse_time, plan_actions, replication, running_sql, runtime_plan, session_mix, stats_skew
from . import idle_txn as tidle
from . import running_mem
from .history import SOURCE as HISTORICAL_LOCK
from .knowledge import QUEUED_DDL_CODE, current_source, fallback_options, manual_fallback, queued_ddl_action, root_state
from . import vacuum_root
from . import replay_conflict
from . import switches as tswitch
from .time_model import session_timeout_items
from . import wait_event_delta as twed


_PAST_WINDOW = re.compile(
    r"昨(?:日|天|晚|夜|晨|早)|前天|上(?:周|星期|个月|月)|刚才|当时|故障时段|"
    r"\d{1,2}[:：]\d{2}\s*(?:至|到|[-~～—])\s*\d{1,2}[:：]\d{2}|"
    r"\d{4}[-年]\d{1,2}[-月]\d{1,2}|\b(?:yesterday|last night)\b", re.I,
)
_ONGOING = re.compile(r"一直到现在|至今仍|目前仍|现在(?:仍|还|依然)|直到现在|此刻仍")
GENERIC_BASIS = "依据是所据记录里的实测读数。"   # 没有专门说法的来源:选择理由只指回所引实测,不另下断言
# 过去的时间词只落在变更事件的分句里(「昨晚上线了一个版本」)、那一句又没说现象,而现象没说已恢复:问的是此刻(v1.6.2)
_CHANGE_EVENT = re.compile(r"上线|发布|发版|变更|升级|部署|割接|改了|调整了")
_SYMPTOM = re.compile(r"慢|卡|超时|报错|失败|高|满|故障|异常|阻塞|堵|抖")
_RECOVERED = re.compile(r"好了|恢复|消失|结束了|过去了|停了")
_CLAUSE = re.compile(r"[，。,；;！？!?\n]")
# 原话里另有一句在说此刻的现象(v1.7.3 rc8):有现象词,又有「此刻 / N 分钟前开始」这类说法,没有过去的时间词、没说已恢复;
# 说到过去的几句只是笼统地提一句以前也出过(没有钟点、日期)—— 那是背景,问的是此刻(「上周也出过一次……现在怎么处理」)
_SENTENCE = re.compile(r"[。！？!?\n]")
_NOW_ONSET = re.compile(r"(?:\d+|[一二两三四五六七八九十几半])\s*个?\s*多?\s*(?:分钟|小时|刻钟)\s*(?:之|以)?前\s*(?:就)?(?:开始|起)|"
                        r"一刻钟\s*(?:之|以)?前|现在|此刻|目前|眼下|正在|当前")
_EXPLICIT_PAST = re.compile(r"\d{1,2}\s*[:：点]|\d{4}[-年]\d{1,2}|\d{1,2}\s*[月号日]")
_RELATION = r"[a-z_][a-z0-9_$]*\.[a-z_][a-z0-9_$]*"
_QUALIFIED_TABLE = re.compile(r"\b(?:from|update|into|join|table)\s+(" + _RELATION + ")", re.I | re.ASCII)
_NAMED_RELATION = re.compile(r"(?<![a-z0-9_$.])" + _RELATION + r"(?![a-z0-9_$.])", re.I | re.ASCII)
_LOCK_SYMPTOM = re.compile(r"阻塞|持锁|锁等待|卡住|卡顿|排队|\bblock(?:ed|ing)?\b", re.I)
_WRITE_OR_LOCK = re.compile(r"更新|写入|下单|事务|锁链|持锁|锁等待|\bupdate\b", re.I)
# 同一应用拼常量的那一拨只在问 CPU、负载或变慢时作候选
_COHORT_QUESTION = re.compile(r"cpu|处理器|负载|压力|变慢|很慢|慢了|卡", re.I)


_PASTED_SQL = re.compile(r"```.*?```|`[^`]*`|'[^'\n]*'", re.S)


def _prose(query_text):
    """去掉贴进来的 SQL 片段(代码块、反引号、单引号字面量):语句里的日期常量不是所问时段。"""
    return _PASTED_SQL.sub(" ", str(query_text or ""))


def _now_with_past_background(text):
    """每句去掉带过去时间词的分句后,剩下的仍有现象词与此刻 / 刚开始的说法、没说已恢复;过去的分句都没有钟点和日期。"""
    rests = ["，".join(c for c in _CLAUSE.split(s) if not _PAST_WINDOW.search(c)) for s in _SENTENCE.split(text)]
    now = any(_SYMPTOM.search(r) and _NOW_ONSET.search(r) and not _RECOVERED.search(r) for r in rests)
    return now and not any(_EXPLICIT_PAST.search(c) for c in _CLAUSE.split(text) if _PAST_WINDOW.search(c))


def historical_question(query_text):
    query_text = _prose(query_text)
    if not _PAST_WINDOW.search(query_text) or _ONGOING.search(query_text):
        return False
    if _now_with_past_background(query_text):
        return False
    past = [c for c in _CLAUSE.split(query_text) if _PAST_WINDOW.search(c)]
    change_only = all(_CHANGE_EVENT.search(c) and not _SYMPTOM.search(c) for c in past)
    return not change_only or bool(_RECOVERED.search(query_text))


def asked_past(query_text, topics=None):
    """问的是不是过去的事(v1.7.0)。runtime(topics 为 None)照旧按原话(historical_question);
    巡检有画像而没有原话时不算过去 —— 巡检关心此刻状态,所问时段由评估窗口(eval_window 的 window 档)另行表达。"""
    if topics is not None and not str(query_text or "").strip():
        return False
    return historical_question(query_text)


def fact_question(query_text):
    if re.search(r"变慢|超时|卡[顿住死]|阻塞|原因|调优|异常|并行|慢\s*SQL|故障|压力|激增|飙升", query_text, re.I):
        return False
    return bool(re.search(r"(?:什么|哪个|多少|查询|查看|告诉我).{0,6}版本|版本.{0,6}(?:多少|是什么)|"
                          r"数据库版本|当前版本|版本号|主备角色|登录账号|登录用户|"
                          r"是主库还是备(?:库|机)|当前(?:库名|数据库名|会话号).{0,8}(?:多少|什么)|"
                          r"支持哪些(?:功能|技能)|有哪些(?:功能|技能)", query_text))


def question_class(query_text):
    """问题类别(v1.6.1):有标准答案可查的短问题(版本、主备、账号、能力清单)是搜索类,其余诊断问题是分析类。"""
    from .budget import QUESTION_ANALYSIS, QUESTION_SEARCH
    return QUESTION_SEARCH if fact_question(query_text or "") else QUESTION_ANALYSIS


def lock_question_text(question):
    """更新阻塞与另一条慢查询分别查证，仅用前一现象指定的对象匹配阻塞链。"""
    sql = explicit_select(question)
    if sql:
        parts = re.split(r"[，,；;。]|\bbut\b|另一边|另一路", question.replace(sql, ""), flags=re.I)
        write_issues = [s for s in parts if _LOCK_SYMPTOM.search(s) and _WRITE_OR_LOCK.search(s)]
        if write_issues and any("查询" in s or "报表" in s or "SQL" in s.upper() for s in parts if s not in write_issues):
            return "，".join(write_issues)
    return question


def _question_tables(question):
    return {m[1].lower() for m in _QUALIFIED_TABLE.finditer(question)} or {
        m[0].lower() for m in _NAMED_RELATION.finditer(question)}


def _fact(item):
    return {k: getattr(item, k) for k in ("id", "summary", "metric", "value", "baseline", "contribution_pct")}


def _candidate(item, title, primary_object, magnitude=(), context=()):
    magnitude = magnitude or [item]
    group = {ev.id: ev for ev in [item, *magnitude, *context]}
    return {
        "candidate_id": item.id, "title": title, "primary_object": primary_object,
        "evidence_ids": list(group),
        "confirm_check": {
            "exists_ids": [item.id], "time_match_ids": [item.id],
            "magnitude_ids": [ev.id for ev in magnitude], "chain_closed_ids": [item.id],
        },
        "facts": [_fact(ev) for ev in group.values()],
    }


def _lock_candidate(item, shares, settings, risks, rows=()):
    if item.metric == "lock_cycle":
        return _candidate(item, "阻塞链形成环形等待", "阻塞链")
    if item.metric not in ("root_waiters", ""):
        return None
    obj = item.objects[0] if item.objects else ""
    primary = ("pid=" + obj) if obj.isdigit() else obj
    title = "空闲事务持锁阻塞后续请求" if root_state(item) == "idle in transaction" else "根会话持锁阻塞后续请求"
    related_shares = [s for s in shares if set(s.objects).intersection(item.objects)]
    cleanup = vacuum_root.kind(item)
    if cleanup:   # 根会话是自动清理:不挂回滚风险,挂此刻的清理状态(在跑的 worker、各库事务号年龄)
        context = [*settings, *vacuum_root.state_context(item, rows)]
        return _candidate(item, vacuum_root.title(cleanup, context), primary, magnitude=related_shares, context=context)
    related_risks = [r for r in risks if primary in r.objects and isinstance(r.value, dict)
                     and str(r.value.get("pid")) == obj and str(r.value.get("sessionid")) in item.objects]
    if lock_hot.rotating(item):   # 高频短事务排队(v1.7.3):挂自治事务会话与候选调用方、此刻会话按等待状态的分布
        mix = [it for it in rows if it.source == session_mix.WAIT_SOURCE][-1:]
        auto = autonomous.present(rows)[-1:] if lock_hot.autonomous_queue(item) else []
        return _candidate(item, lock_hot.title(item), primary, magnitude=related_shares, context=[*auto, *mix])
    if lock_dup.duplicate_statement(item):   # 同一过程拉起了两份:锁等待超时参数与根因无关,不挂
        return _candidate(item, lock_dup.TITLE, primary, magnitude=related_shares, context=related_risks[-1:])
    # 事务内空闲的根会话(v1.7.2 rc9):空闲事务超时、会话超时随锁等待超时一并挂上(0 表示没开),写作时照实写现值
    idle = session_timeout_items(rows) if root_state(item) == "idle in transaction" else []
    return _candidate(item, title, primary, magnitude=related_shares, context=[*settings, *idle, *related_risks[-1:]])


def _cohort_wanted(query_text, topics, sw):
    """同一应用拼常量的那一拨要不要作候选:runtime 看原话(问 CPU、负载或变慢);巡检看画像有没有开 CPU / 变慢。"""
    return bool(_COHORT_QUESTION.search(query_text)) if topics is None else (sw.cpu or sw.slow)


def _io_asked(topics, sw):
    """读写这一路是不是问到的:画像全开时只是顺带采(同 switches.cpu_asked),读盘长语句随采样时有时无,只作证据。"""
    return sw.io and (topics is None or frozenset(topics) != tswitch.ALL_TOPICS)


def _idle_asked(topics, sw):
    """按语句归并的事务中空闲(v1.7.3):runtime 首诊照常出;巡检画像只在问到连接或锁、且不是画像全开时出
    (画像全开时这一维只是顺带采到,同 _io_asked)。"""
    return topics is None or ((sw.conn or sw.lock) and frozenset(topics) != tswitch.ALL_TOPICS)


def _mix_candidate(item, rows, query_text, topics=None):
    """会话构成(session_mix)与连接构成(conn_mix)的候选;背景证据(分布、复制分段)挂作上下文。"""
    sw = tswitch.resolve(query_text, topics)
    if item.source == session_mix.COMMIT_SOURCE and session_mix.commit_candidate(item, query_text):
        context = [it for it in rows if it.source in (session_mix.WAIT_SOURCE, replication.LAG_SOURCE)]
        return _candidate(item, session_mix.COMMIT_TITLE, session_mix.COMMIT_OBJECT, context=context)
    if item.source == session_mix.COHORT_SOURCE and item.objects and _cohort_wanted(query_text, topics, sw):
        parsing = [it for it in rows if it.source == parse_time.SOURCE][-1:]     # 解析耗时暴涨:量级佐证
        return _candidate(item, session_mix.COHORT_TITLE, "应用 " + str(item.objects[0]), context=parsing)
    if item.source == conn_mix.IDLE_SOURCE and item.objects and sw.conn:
        context = [it for it in rows if it.source == conn_mix.MIX_SOURCE][-1:]
        return _candidate(item, conn_mix.idle_title(item), "应用 " + str(item.objects[0]), context=context)
    if item.source == stats_skew.SOURCE and item.objects and sw.stats:
        # 此刻还在跑、读这张表的长语句挂作上下文:它们慢在失真的计划上
        return _candidate(item, stats_skew.TITLE, str(item.objects[0]), context=_table_readers(item.objects[0], rows))
    return None


def _reads(item, table):
    """条目的对象里有这张表:带模式的全名相同,或对象是裸表名(计划节点里常不带模式)且表名相同。"""
    full, bare = str(table).lower(), str(table).lower().split(".")[-1]
    return any(o == full or ("." not in o and o == bare) for o in (str(x).lower() for x in item.objects[1:]))


def _table_readers(table, rows):
    """此刻仍在执行、读这张表的长语句(running_sql),最多 stats_skew.READERS_MAX 条。语句只截了前一段、
    看不到 FROM 时,同一会话的运行态计划(扫描节点 on 这张表)也算它在读。"""
    plan_pids = {str(it.objects[0]) for it in rows
                 if it.source == runtime_plan.PLAN_SOURCE and it.objects and _reads(it, table)}
    return [it for it in rows if it.source == running_sql.SOURCE and it.objects
            and (_reads(it, table) or str(it.objects[0]) in plan_pids)][:stats_skew.READERS_MAX]


def _skewed_table(item, evidence):
    """长语句读的表统计信息严重失真(stats_skew 的实测)时返回表名,取消理由与重跑条件按统计失真写。"""
    return next((str(it.objects[0]) for it in evidence if it.source == stats_skew.SOURCE and it.objects
                 and it.kind == "measured" and it.confirmed
                 and item in _table_readers(it.objects[0], [item, *_same_pid_plans(item, evidence)])), "")


def _same_pid_plans(item, evidence):
    return [it for it in evidence if it.source == runtime_plan.PLAN_SOURCE and it.objects[:1] == item.objects[:1]]


PLAN_CHANGED_TITLE = "指定查询在语句历史里换了执行计划"
GENERIC_SKEW_TITLE = "，缓存的通用计划在倾斜列上低估行数"
BIND_CONTRAST_TITLE = "指定查询在跑的计划不看绑定值，与按取值规划的连接方式不同"


def _plan_title(summary):
    # 计划证据带语句历史里的计划变化(v1.7.3 rc8,sqltune ledgerfacts):现做的估算计划只是此刻按取值重新规划的结果,
    # 标题按变化说,不按估算计划里的扫描方式说;同时算出通用计划在倾斜列上低估时一并点明
    skew = GENERIC_SKEW_TITLE if analyze_moment.SKEW_HEAD in summary else ""
    if analyze_moment.CHANGE_HEAD in summary:
        return PLAN_CHANGED_TITLE + skew
    # 在跑的计划带绑定参数占位、与现做的估算计划连接方式不同(bindcontrast):估算计划的扫描方式不是在跑的计划
    if analyze_moment.CONTRAST_HEAD in summary:
        return BIND_CONTRAST_TITLE + skew
    # 用户 SQL 或索引定义也可能含有算子名称，只认计划段。
    plan = re.split(r"(?:估算|实际)执行计划[：:]", summary, maxsplit=1)
    if len(plan) != 2:
        return ""
    ops = plan[1].split("已核对索引目录", 1)[0]
    if re.search(r"\b(?:Seq Scan|CStore Scan)\b", ops, re.I):
        return "指定查询的计划使用全表扫描"
    if re.search(r"\bSort\b", ops):
        return "指定查询的计划需要排序"
    return plan_actions.TITLE if plan_actions.reorder(summary) else ""


def _idle_lead_candidate(lead, rows):
    """事务中空闲按语句归并里主次分明的那一类(v1.7.3,口径见 idle_txn.py):会话数作存在性与量级,近 10 分钟新开作时间吻合,
    两条一起作因果闭环(只记了概况时都是概况那一条)。同一次取数的概况(其余各类也在里面,写作拿它们作对照)
    与空闲事务超时、会话超时现值挂作上下文。"""
    context = [it for it in (lead.recent, lead.head) if it is not None] + session_timeout_items(rows)
    found = _candidate(lead.count, tidle.LEAD_TITLE, lead.target, context=context)
    check = {**found["confirm_check"], "time_match_ids": [lead.recent.id], "chain_closed_ids": list(lead.ids)}
    return {**found, "confirm_check": check}


def _replication_candidate(item, rows, query_text):
    """备库:回放在推进只是追不上 → 潜在根因(写入大户在主库);回放停住、有更早开始的查询挡着 → 与回放冲突的查询
    (量级是本机未回放);回放停住却没有这样的查询 → 「回放停住」潜在根因。主库:日志用量遥遥领先的会话。"""
    kind = replication.candidate_kind(item, query_text)
    if kind == "standby":
        return {**_candidate(item, replication.STANDBY_TITLE, replication.STANDBY_OBJECT),
                "missing": replication.STANDBY_MISSING}
    if kind == "conflict":   # 量级(未回放字节、已停多久)就在这条证据里;备库回放那条是另一个对象,不挂进来
        return _candidate(item, replay_conflict.TITLE, "pid=" + item.objects[0])
    if kind == "stalled":
        if any(replication.candidate_kind(it, query_text) == "conflict" for it in rows):
            return None
        return {**_candidate(item, replay_conflict.STALL_TITLE, replay_conflict.STALL_OBJECT),
                "missing": replay_conflict.STALL_MISSING}
    rate, lag = replication.writer_support(rows)
    if not rate or not lag:
        return None
    return _candidate(item, replication.WRITER_TITLE, "pid=" + item.objects[0], magnitude=[item, *rate[-1:]],
                      context=lag[-1:])


def candidate_causes(items, *, query_text="", eval_window=None, topics=None):
    """供首诊与提交判断共用。累计排行、变更次数、空闲计数和参数本身不能建立因果链。

    topics 是巡检的现象画像主题(switches.py,v1.7.0):给了就按画像决定 CPU / 连接 / 统计 / 读写这几类
    候选要不要出,不再读原话;None(runtime)与 1.6.2 一致。"""
    if topics is None and fact_question(query_text):
        return []
    sw = tswitch.resolve(query_text, topics)
    rows = [it for it in items if it.id and it.kind == "measured" and it.confirmed]
    past = asked_past(query_text, topics) or (eval_window or {}).get("mode") == "window"
    locks = [it for it in rows if it.source == "triage.lock_chain"]
    shares = [it for it in rows if it.metric == "realtime_lock_wait_ratio_pct"] if len(locks) == 1 else []
    settings = [it for it in rows if it.source == "env.profile" and it.metric == "lockwait_timeout_seconds"]
    risks = [it for it in rows if it.source == "confirm.xact_rollback_risk" and it.metric == "rollback_observation"]
    lock_text = lock_question_text(query_text)
    lock_tables = _question_tables(lock_text)
    query_tables = _question_tables(explicit_select(query_text) or query_text)
    # 只出最近一次取数的那一类(v1.7.3)
    idle_lead = next(iter(tidle.leads(rows)), None) if not past and _idle_asked(topics, sw) else None
    found = []
    for item in rows:
        objects = {str(o).lower() for o in item.objects}
        if item.source == "triage.lock_chain":   # 持锁方正在执行的过程 / 表也算问到了(问「某过程为什么慢」)
            objects |= set(_question_tables(lock_dup.holder_statement(item)))
        if idle_lead and item is idle_lead.count:      # 归并那一类语句里的表也算问到了
            objects |= set(_question_tables(idle_lead.target))
        requested_tables = lock_tables if item.source in ("triage.lock_chain", HISTORICAL_LOCK) else query_tables
        if requested_tables and not requested_tables.intersection(objects):
            continue
        candidate = None
        if item.source == HISTORICAL_LOCK and item.metric == "historical_root_waiters" and item.objects and eval_window:
            begin, end, observed = (parse_ts(v) for v in (eval_window.get("begin"), eval_window.get("end"), item.ts))
            if begin and end and observed and begin <= observed <= end:
                candidate = _candidate(item, "故障时段持锁会话阻塞后续请求", "会话 " + item.objects[0])
        elif item.source == "triage.lock_chain" and not past:
            if not re.search(r"\bselect\b", query_text, re.I) or _LOCK_SYMPTOM.search(query_text):
                candidate = _lock_candidate(item, shares, settings, risks, rows)
        elif item.source == "sqltune.plan" and item.metric == "observed_plan" and item.objects and not past:
            title = _plan_title(item.summary)
            if title:
                candidate = _candidate(item, title, "、".join(item.objects))
        elif (item.source == running_sql.SOURCE and item.metric == running_sql.METRIC and item.objects
              and item.objects[0].isdigit() and not past and _io_asked(topics, sw)):
            plans = [it for it in rows if it.source == runtime_plan.PLAN_SOURCE and it.objects[:1] == item.objects[:1]]
            candidate = _candidate(item, running_sql.CANDIDATE_TITLE, "pid=" + item.objects[0], context=plans[-1:])
        elif item.source == running_mem.SOURCE and item.metric == running_mem.METRIC and item.objects and not past:
            context = [it for it in rows if it.metric == running_mem.PRESSURE_METRIC or (
                it.source == runtime_plan.PLAN_SOURCE and it.objects[:1] == item.objects[:1])]
            candidate = _candidate(item, running_mem.CANDIDATE_TITLE, "pid=" + item.objects[0], context=context)
        elif (item.source == cpu_rank.SESSION_SOURCE and item.objects and not past
              and (sw.cpu or sw.slow)):
            candidate = _candidate(item, cpu_rank.CANDIDATE_TITLE, "SQL " + item.objects[0],
                                   context=[it for it in rows if it.source == cpu_rank.CONTRAST_SOURCE][-1:])
        elif not past and replication.candidate_kind(item, query_text):
            candidate = _replication_candidate(item, rows, query_text)
        elif item.source in (*session_mix.SOURCES, *conn_mix.SOURCES, *stats_skew.SOURCES) and not past:
            candidate = _mix_candidate(item, rows, query_text, topics)
        elif idle_lead and item is idle_lead.count:
            candidate = _idle_lead_candidate(idle_lead, rows)
        elif item.metric == twed.METRIC_SURGE and item.objects and not any(c["title"] == twed.TITLE for c in found):
            # IO 事件次数持平、单次耗时暴涨(首诊或时段对比):库外原因只能作潜在根因,不给数据库侧处置
            candidate = {**_candidate(item, twed.TITLE, "、".join(item.objects), magnitude=[item, *twed.shift_rows(rows)]),
                         "missing": twed.MISSING}
        elif item.source == "triage.sql_delta" and item.metric in ("sql_calls_surge", "sql_new_load"):
            if item.objects and not re.search(r"单次|接口慢|请求慢", query_text):
                title = "语句调用增加，推高窗口内累计耗时" if item.metric == "sql_calls_surge" else "新增业务语句贡献窗口内耗时增量"
                candidate = _candidate(item, title, "SQL " + item.objects[0])
        if candidate:
            found.append(candidate)
    # 统计失真是读那张表的语句变慢的上游原因(v1.6.2):排在最前,模板与摘要先给它
    upstream = {it.id for it in rows if it.source == stats_skew.SOURCE}
    return sorted(found, key=lambda c: c["candidate_id"] not in upstream)


def _action(item, target, kind, text, verify, risk, *, executor="DBA", priority="P1", approval="不需要", role=""):
    from ..evidence.schema import ActionItem

    return ActionItem(priority=priority, owner="app" if executor == "应用侧" else "dba", kind=kind,
                      executor=executor, approval=approval, text=text, target=target, evidence_ids=(item.id,),
                      manual=True, verify=verify, risk_reason=risk, why=_action_basis(item),
                      role=role or {"P0": "止血", "P1": "优化", "P2": "复查"}[priority])


def _action_basis(item):
    if item.source == "sqltune.plan":
        return _plan_title(item.summary)
    if item.source == "triage.sql_delta":
        return "这条语句的调用量及累计耗时已与基线窗口作过对照。"
    if item.source == running_sql.SOURCE:
        return "该语句在本次连续采样中一直在执行，等待以磁盘读写为主。"
    if item.source == replication.WRITER_SOURCE:
        return replication.WRITER_BASIS
    if item.source == replication.CONFLICT_SOURCE:
        return replay_conflict.BASIS
    if item.source == cpu_rank.SESSION_SOURCE:
        return cpu_rank.BASIS
    extra = {session_mix.COMMIT_SOURCE: session_mix.COMMIT_BASIS, session_mix.COHORT_SOURCE: session_mix.COHORT_BASIS,
             conn_mix.IDLE_SOURCE: conn_mix.IDLE_BASIS, stats_skew.SOURCE: stats_skew.BASIS,
             running_mem.SOURCE: running_mem.BASIS}.get(item.source)
    if extra:
        return extra
    if item.metric == twed.METRIC_SURGE:
        return twed.BASIS
    if item.category == tidle.GROUP_DIM:
        return tidle.LEAD_BASIS
    if item.source not in ("triage.lock_chain", HISTORICAL_LOCK):   # 「阻塞链根部」只说锁链来源:别的候选照抄就是没依据的说法
        return GENERIC_BASIS
    if item.source == "triage.lock_chain" and lock_hot.rotating(item):
        return lock_hot.basis(item)
    if item.source == "triage.lock_chain" and lock_dup.duplicate_statement(item):
        return lock_dup.BASIS
    return "阻塞链已采到环形等待。" if item.metric == "lock_cycle" else "该会话位于本次实测阻塞链的根部。"


def _lock_action(item):
    if item.value is not None and (not isinstance(item.value, (float, int)) or item.value <= 0):
        return None
    if item.metric == "lock_cycle":
        return _action(item, "阻塞链", "复查观察", "采集环内各事务已持有和正在等待的锁，核对它们的加锁次序。",
                       "按相同业务路径复查阻塞链是否再次成环。", "环可能在下次采样前解除，需保留本次锁链。", priority="P2")
    if not item.objects or not item.objects[0].isdecimal():
        return None
    cleanup = vacuum_root.actions(item)
    if cleanup:   # 根会话是自动清理:不请应用释放锁、不提回滚,止血是被挡操作撤回(见 vacuum_root)
        return cleanup[0]
    target = "pid=" + item.objects[0]
    app = item.objects[1] if len(item.objects) > 1 else ""
    owner = (app + " 的应用负责人" if app not in ("lock", "-") and re.fullmatch(r"[a-z][a-z0-9_-]*", app, re.I)
             else "应用负责人")
    if lock_hot.rotating(item):   # 止血是降低打到这一行的并发,不请应用核对根会话、不结束根会话
        return _action(item, target, "应用侧处理", lock_hot.relief_text("应用负责人", lock_hot.autonomous_queue(item)),
                       lock_hot.RELIEF_VERIFY, lock_hot.RELIEF_RISK, executor="应用侧", priority="P0",
                       approval="需要且待审批")
    if lock_dup.duplicate_statement(item):
        return _action(item, target, "应用侧处理", lock_dup.fix_text(owner), lock_dup.VERIFY, lock_dup.RISK,
                       executor="应用侧", priority="P0", approval="需要且待审批")
    if root_state(item) == "idle in transaction":
        text = f"由{owner}核对持锁会话 {target} 对应的业务请求，确认业务结果后提交或回滚该事务。"
    else:
        text = f"请{owner}核对持锁会话 {target} 的业务请求进度，在事务正常收尾时释放所持的锁。"
    return _action(item, target, "应用侧处理", text, "复查该会话的阻塞链是否消失、原先排队的请求能否完成。",
                   "回滚会撤销未提交的修改，须由业务负责人确认事务结果。", executor="应用侧",
                   priority="P0", approval="需要且待审批")


def _flip_actions(item, query, evidence=()):
    """计划证据同时带计划变化与通用计划在倾斜列上的估算(plan_actions.generic_flip,v1.7.3 rc8):止血二选一
    (语句级 SQL PATCH 绑 use_cplan,要有记下的语句号;应用账号级 plan_cache_mode,要计划证据里有这个参数的读数),
    外加根治方向。点名的语句不是这条时不给。"""
    if not plan_actions.generic_flip(item.summary):
        return []
    requested = explicit_select(query)
    sql, sep, _ = item.summary.partition("。")
    if requested and (not sep or comparison_tokens(sql.removeprefix("本次语句 ")) != comparison_tokens(requested)):
        return []
    sql_id = plan_actions.flip_sql_id(item.summary)
    reading, account = next(((it, name) for it in evidence if it.source == running_sql.SOURCE
                             and (name := plan_actions.account_of(it.summary, sql_id))), (None, ""))
    out, ready = [], plan_actions.custom_plan_ready(item.summary)
    if sql_id:
        patch = _action(item, sql_id, "改语句", plan_actions.patch_text(sql_id, ready), plan_actions.PATCH_VERIFY,
                        plan_actions.PATCH_RISK, priority="P0", approval="需要且待审批", role="止血")
        out.append(replace(patch, rollback=plan_actions.patch_rollback(sql_id)))
    if ready:
        custom = _action(item, plan_actions.CUSTOM_PARAM, "调参数", plan_actions.custom_plan_text(account),
                         plan_actions.CUSTOM_VERIFY, plan_actions.CUSTOM_RISK, priority="P0", approval="需要且待审批",
                         role="止血")
        out.append(replace(custom, rollback=plan_actions.custom_plan_rollback(account),
                           evidence_ids=custom.evidence_ids + ((reading.id,) if reading is not None else ())))
    out.append(_action(item, sql_id or "、".join(item.objects), "复查观察", plan_actions.FIX_TEXT, plan_actions.FIX_VERIFY,
                       plan_actions.FIX_RISK, approval="需要且待审批", role="根治"))
    return out


def _plan_action(item, query):
    from ..evidence import grounding

    if len(item.objects) != 1 or not re.fullmatch(_RELATION, item.objects[0], re.I | re.ASCII):
        return None
    table = item.objects[0]
    sql, sep, plan = item.summary.partition("。")
    requested = explicit_select(query)
    if requested and (not sep or comparison_tokens(sql.removeprefix("本次语句 ")) != comparison_tokens(requested)):
        return None
    operators, catalog_sep, indexes = plan.partition("已核对索引目录")
    # 只为计划中原样出现的简单等值过滤列提供测试方案；已有同列索引时先复核原计划。
    key = re.search(r"(?:^|\n)\s*Filter:\s*\(+\s*(?:[a-z_][\w$]*\.)?([a-z_][\w$]*)\s*=\s*(?:[-+]?\d+|\$\d+|')",
                    operators, re.I | re.ASCII)
    if (catalog_sep and key and re.search(r"\bSeq Scan\b", operators, re.I)
            and grounding._index_columns_observed({"table": table, "columns": key[1]}, [item])
            and not re.search(r'\(\s*"?' + re.escape(key[1]) + r'"?(?![\w$])', indexes.partition("。")[0], re.I)):
        return _action(item, table, "建索引", f"在测试库为 {table} 建立 ({key[1]}) 索引，使用原语句和同一绑定值做对照。",
                       "对比建索引前后的执行计划和实测耗时，再决定是否申请上线。", "索引占用空间，后续写入也需维护索引。",
                       approval="需要且待审批", role="根治")
    # 索引扫描的等值列排在范围列之后、目录里又没有以该等值列打头的索引:(等值列, 范围列) 在线建索引
    found = plan_actions.reorder(item.summary, table) if catalog_sep else None
    columns = ", ".join(found.proposal) if found else ""
    if (found and not found.covered
            and grounding._index_columns_observed({"table": table, "columns": columns}, [item])):
        hot = plan_actions.sudden(item.summary)      # 计划证据带「突然变慢」:P0 止血,否则 P1 根治
        return _action(item, table, "建索引", plan_actions.index_text(table, columns, urgent=hot),
                       plan_actions.URGENT_VERIFY if hot else plan_actions.VERIFY, plan_actions.INDEX_RISK,
                       priority="P0" if hot else "P1", approval="需要且待审批", role="止血" if hot else "根治")
    node = "排序" if "排序" in _plan_title(item.summary) else "扫描"
    return _action(item, table, "复查观察", f"在测试库核对 {table} 在原查询中的{node}开销，使用相同绑定值测量运行时间。",
                   "记录原计划节点的实际行数与耗时，和估算行数对照。", "执行原查询会消耗测试库资源。", priority="P2")


def _base_action(item, query, evidence=()):
    if item.source == HISTORICAL_LOCK:
        if not re.search(r"窗内最后状态 idle in transaction|等待 (?:transactionid|tuple)\b", item.summary.partition("，等待方语句")[0], re.I):
            return _action(item, "会话 " + item.objects[0], "复查观察", "核对历史持锁请求对应的应用日志和释放锁的时机。",
                           "按相同业务时段重新采样，比较等待是否复现。", "历史会话号可能已复用。", priority="P2")
        return _action(item, "会话 " + item.objects[0], "应用侧处理",
                       "核对历史持锁请求的事务边界，将可独立的耗时步骤移至事务外，业务结束时及时提交或回滚。",
                       "在相同业务路径复测，再按时段核对等待是否消失。",
                       "调整事务边界须保持业务原子性，经测试和发布审批后实施。历史会话号可能已复用。",
                       executor="应用侧", approval="需要且待审批", role="根治")
    if item.source == "triage.lock_chain":
        return _lock_action(item)
    if item.source == "sqltune.plan":
        flip = _flip_actions(item, query, evidence)
        return flip[0] if flip else _plan_action(item, query)
    if item.source == "triage.sql_delta" and item.objects:
        target = item.objects[0]
        return _action(item, target, "复查观察", f"请应用负责人按语句编号 {target} 核对窗口内的调用来源和频次。",
                       "在相同业务时段比较该语句的调用次数、累计耗时和单次耗时。", "比较时段的业务量不同会影响结果。",
                       executor="应用侧", priority="P2")
    if item.source == replication.WRITER_SOURCE and item.objects and item.objects[0].isdigit():
        return _action(item, "pid=" + item.objects[0], "应用侧处理", replication.throttle_text(item),
                       replication.THROTTLE_VERIFY, replication.THROTTLE_RISK, executor="应用侧", priority="P0",
                       approval="需要且待审批")
    if item.source == replication.CONFLICT_SOURCE and item.objects and str(item.objects[0]).isdigit():
        # 止血:通知查询方,确认可以中断后由应用侧取消挡住回放的查询(结束会话须另行审批,不作可直接执行的处置)
        return _action(item, "pid=" + item.objects[0], "应用侧处理", replay_conflict.cancel_text(item),
                       replay_conflict.CANCEL_VERIFY, replay_conflict.CANCEL_RISK, executor="应用侧", priority="P0",
                       approval="需要且待审批")
    if item.source == cpu_rank.SESSION_SOURCE and item.objects:
        if _CHANGE_EVENT.search(query or ""):   # 问上线 / 变更后:先核对上线前后的计划与索引,限流不排 P0
            return _action(item, item.objects[0], "复查观察", plan_actions.change_check_text(item),
                           plan_actions.CHANGE_VERIFY, cpu_rank.PLAN_RISK, priority="P2")
        # 止血:此刻吃 CPU 的语句由应用侧降低调用频率(需人工执行、待审批)
        return _action(item, item.objects[0], "应用侧处理", cpu_rank.throttle_text(item),
                       cpu_rank.THROTTLE_VERIFY, cpu_rank.THROTTLE_RISK, executor="应用侧", priority="P0",
                       approval="需要且待审批")
    lead = tidle.lead_of(item, evidence)
    if lead is not None:   # 事务中空闲按语句归并里主次分明的那一类(v1.7.3):应用侧确认后提交或回滚(止血)
        return _action(item, lead.target, "应用侧处理", tidle.SETTLE_TEXT, tidle.SETTLE_VERIFY, tidle.SETTLE_RISK,
                       executor="应用侧", priority="P0", approval="需要且待审批")
    if item.metric == twed.METRIC_SURGE and item.objects:   # 存储侧响应变慢:只给核对存储侧的复查
        return _action(item, "、".join(item.objects), "复查观察", twed.REVIEW_TEXT, twed.REVIEW_VERIFY, twed.REVIEW_RISK)
    mixed = _mix_action(item, evidence)
    if mixed is not None:
        return mixed
    if item.source == running_mem.SOURCE and item.objects:   # 占着大量动态内存的长语句:先取消(P0),断开会话走人工后备
        return _action(item, "pid=" + item.objects[0], "应用侧处理", running_mem.cancel_text(item),
                       running_mem.CANCEL_VERIFY, running_sql.cancel_risk(item), executor="应用侧",
                       priority="P0", approval="需要且待审批")
    if item.source == running_sql.SOURCE and item.objects and item.objects[0].isdigit():
        # 止血:仍在执行、以磁盘读写为主的长语句,确认可中断后取消(需人工执行、待审批);读统计失真的表时按失真写
        skewed = _skewed_table(item, evidence)
        return _action(item, "pid=" + item.objects[0], "应用侧处理", running_sql.cancel_text(item, skewed),
                       running_sql.cancel_verify(item), running_sql.cancel_risk(item, skewed), executor="应用侧",
                       priority="P0", approval="需要且待审批")
    return None


def _mix_action(item, evidence=()):
    """会话构成 / 连接构成候选的首选处置:提交等同步备先核对复制;拼常量改绑定变量;空闲连接大户查连接池。"""
    if item.source == session_mix.COMMIT_SOURCE:
        lag = any(it.source == replication.LAG_SOURCE and it.kind == "measured" and it.confirmed for it in evidence)
        return _action(item, session_mix.COMMIT_OBJECT, "复查观察", session_mix.commit_check_text(lag),
                       session_mix.COMMIT_VERIFY, session_mix.COMMIT_RISK, priority="P1")
    if item.source == session_mix.COHORT_SOURCE and item.objects:
        return _action(item, str(item.objects[0]), "改语句", session_mix.cohort_fix_text(item),
                       session_mix.COHORT_VERIFY, session_mix.COHORT_RISK, executor="应用侧",
                       approval="需要且待审批", role="根治")
    if item.source == conn_mix.IDLE_SOURCE and item.objects:
        return _action(item, str(item.objects[0]), "应用侧处理", conn_mix.fix_text(item), conn_mix.IDLE_VERIFY,
                       conn_mix.IDLE_RISK, executor="应用侧", priority="P0", approval="需要且待审批")
    if item.source == stats_skew.SOURCE and item.objects:
        return _action(item, str(item.objects[0]), "收集统计信息",
                       stats_skew.fix_text(item, bool(_reader_pids(item, evidence))), stats_skew.FIX_VERIFY,
                       stats_skew.FIX_RISK, priority="P0", approval="需要且待审批", role="根治")
    return None


def _reader_pids(item, evidence):
    """统计失真候选上挂的、仍在读这张表的长语句的会话号(止血项取消它们)。"""
    rows = [it for it in evidence if it.kind == "measured" and it.confirmed]
    return [str(it.objects[0]) for it in _table_readers(item.objects[0], rows) if str(it.objects[0]).isdigit()]


def _reader_apps(item, evidence):
    """同上那些长语句的应用名(证据摘要里有的),止血项写在会话号后面的括号里。"""
    rows = [it for it in evidence if it.kind == "measured" and it.confirmed]
    return [running_sql.app_name(it) for it in _table_readers(item.objects[0], rows) if str(it.objects[0]).isdigit()]


def _running_sql_options(item, evidence):
    """长语句止血之外的两项:此刻计划的复查(P2),运行态计划里有大排序时的改写(P1 根治)。"""
    target = "pid=" + item.objects[0]
    options = [_action(item, target, "复查观察",
                       f"在会话 {target} 仍在执行时查看该语句此刻的执行计划，核对读写量大的计划节点（全表扫描、排序或哈希写临时文件）。",
                       "复查该会话是否仍在执行，以及磁盘读写是否随它结束而回落。",
                       "语句可能在复查前已经结束，届时此刻的执行计划已取不到。", priority="P2")]
    plans = [it for it in evidence if it.source == runtime_plan.PLAN_SOURCE and it.objects[:1] == item.objects[:1]]
    if plans and runtime_plan.plan_shows_sort(plans[-1]) and not _skewed_table(item, evidence):
        options.append(_action(item, target, "改语句", running_sql.rewrite_text(item), running_sql.REWRITE_VERIFY,
                               running_sql.REWRITE_RISK, executor="应用侧", approval="需要且待审批", role="根治"))
    return options


def _extra_options(item, evidence, query=""):
    """止血之外按证据补的处置:长语句见 _running_sql_options;CPU 头号语句补一项取计划的复查(P2),问上线 / 变更时
    限流降为 P1(取计划已并进上线前后的核对);统计失真补取消仍在读该表的长语句(P0);提交等同步备补降级止血(P0)。"""
    if item.source == running_sql.SOURCE:
        return _running_sql_options(item, evidence)
    if item.source == "sqltune.plan":     # 计划突变且通用计划低估:止血第二选项与根治方向(_flip_actions)
        return _flip_actions(item, query, evidence)[1:]
    if lock_hot.rotating(item) and item.objects:   # 高频短事务排队的根治:消除单行串行加锁(P1)
        auto = lock_hot.autonomous_queue(item)
        table = next((str(o) for o in item.objects[2:] if "." in str(o)), "pid=" + str(item.objects[0]))
        return [_action(item, table, "应用侧处理",
                        lock_hot.FIX_TEXT_AUTONOMOUS if auto else lock_hot.FIX_TEXT, lock_hot.FIX_VERIFY,
                        lock_hot.FIX_RISK, executor="应用侧", approval="需要且待审批", role="根治")]
    lead = tidle.lead_of(item, evidence)
    if lead is not None:   # 根治:执行这一类语句的代码路径收紧事务边界(P1)
        return [_action(item, lead.target, "应用侧处理", tidle.BOUNDARY_TEXT, tidle.BOUNDARY_VERIFY, tidle.BOUNDARY_RISK,
                        executor="应用侧", approval="需要且待审批", role="根治")]
    if item.source == running_mem.SOURCE and len(item.objects) > 1:   # 内存挤占的根治:内存上限、改写查询、换到备库(P1)
        return [_action(item, str(item.objects[1]), "改语句", running_mem.rootfix_text(item), running_mem.ROOTFIX_VERIFY,
                        running_mem.ROOTFIX_RISK, executor="应用侧", approval="需要且待审批", role="根治")]
    if item.source == replication.CONFLICT_SOURCE:   # 与回放冲突:DBA 评估冲突等待上限与 hot_standby_feedback(P2)
        return [_action(item, replication.STANDBY_OBJECT, "复查观察", replay_conflict.REVIEW_TEXT,
                        replay_conflict.REVIEW_VERIFY, replay_conflict.REVIEW_RISK, priority="P2")]
    if item.source == cpu_rank.SESSION_SOURCE and _CHANGE_EVENT.search(query or ""):
        return [_action(item, item.objects[0], "应用侧处理", cpu_rank.throttle_text(item), cpu_rank.THROTTLE_VERIFY,
                        cpu_rank.THROTTLE_RISK, executor="应用侧", approval="需要且待审批")]
    if item.source == stats_skew.SOURCE and item.objects:
        pids = _reader_pids(item, evidence)
        return [_action(item, "、".join("pid=" + pid for pid in pids), "应用侧处理",
                        stats_skew.cancel_text(item, pids, _reader_apps(item, evidence)),
                        stats_skew.CANCEL_VERIFY, stats_skew.CANCEL_RISK, executor="应用侧", priority="P0",
                        approval="需要且待审批")] if pids else ()
    if item.source == session_mix.COMMIT_SOURCE and session_mix.commit_relief_ready(item):
        return [_action(item, session_mix.COMMIT_RELIEF_PARAM, "调参数", session_mix.COMMIT_RELIEF,
                        session_mix.COMMIT_RELIEF_VERIFY, session_mix.COMMIT_RELIEF_RISK, priority="P0",
                        approval="需要且待审批")]
    if item.source == cpu_rank.SESSION_SOURCE:
        return [_action(item, item.objects[0], "复查观察", cpu_rank.plan_text(item), cpu_rank.PLAN_VERIFY,
                        cpu_rank.PLAN_RISK, priority="P2")]
    if item.source == session_mix.COHORT_SOURCE and item.objects:
        return [_action(item, str(item.objects[0]), "复查观察", session_mix.cohort_check_text(item),
                        session_mix.COHORT_CHECK_VERIFY, conn_mix.IDLE_CHECK_RISK, priority="P2")]
    if item.source == conn_mix.IDLE_SOURCE and item.objects:
        return [_action(item, str(item.objects[0]), "复查观察", conn_mix.IDLE_CHECK, conn_mix.IDLE_CHECK_VERIFY,
                        conn_mix.IDLE_CHECK_RISK, priority="P2")]
    return ()


def _current_record(item, ledger):
    from ..evidence.grounding import _in_window

    if not item.ts:
        return True  # 旧台账和快照窗口聚合可以没有逐条采样时间。
    if not _in_window(item.ts, ledger.eval_window):
        return False
    if ledger.eval_window.get("mode") == "window" or not ledger.started_at:
        return True
    # 不带时区的采样时刻是库钟点(按东八区解析):首诊开始时刻换到同一参照系再比(库钟与东八区墙钟一致时不变)
    from . import obs_clock
    started_at = ledger.started_at + obs_clock.naive_shift_s(item.ts, getattr(ledger, "instance_key", None))
    sampled = parse_ts(item.ts)
    if sampled is None and re.fullmatch(r"\d\d?:\d{2}(?::\d{2})?", item.ts):
        try:
            clock = time.fromisoformat(item.ts.zfill(5) if len(item.ts) <= 5 else item.ts.zfill(8))
        except ValueError:
            return False
        started = datetime.fromtimestamp(started_at, TZ_SHANGHAI)
        same_day = datetime.combine(started.date(), clock, tzinfo=TZ_SHANGHAI)
        sampled = min((same_day + timedelta(days=d) for d in (-1, 0, 1)), key=lambda stamp: abs(stamp - started))
    # 旧格式只有分钟，当前格式只到秒；比较时保留采样时间原有的精度。
    resolution = 60 if re.fullmatch(r"\d\d?:\d{2}", item.ts) else 1
    return sampled is not None and sampled.timestamp() + resolution > started_at


def kb_action_conditions(ref):
    """从命中源保留适用边界和明确的执行前提，供本次台账反复使用。"""
    keys = ("applies", "versions", "severity", "archived", "status", "superseded", "superseded_by", "current",
            "expires_at", "objects", "signals", "anti_patterns", "action_conditions", "not_applies")
    info = {key: ref.meta[key] for key in keys if key in ref.meta}
    sections = {**(ref.meta.get("sections") or {}), **ref.sections}
    if sections.get("执行前提"):
        info["action_conditions"] = list(dict.fromkeys((*kbtypes.as_list(info.get("action_conditions")), sections["执行前提"])))
    return info


def case_action_material(case):
    info = kb_action_conditions(case)
    sections = {**(case.meta.get("sections") or {}), **case.sections}
    return {
        **info, "id": case.short_id, "title": case.title, "score": case.score,
        "conclusion": case.meta.get("conclusion", ""), "action": sections.get("处置", ""),
        "sections": {k: sections[k] for k in ("现场", "处置", "最终验证") if sections.get(k)},
        "distinguishing_evidence": str(sections.get("区分证据") or "").strip()[:200],
        "historical_observation": str(sections.get("现场") or "").strip()[:200],
        "versions": list(kbtypes.as_list(case.meta.get("versions"))),
        "superseded": case.meta.get("superseded") or [], "expires_at": str(case.meta.get("expires_at") or ""),
        "anti_patterns": list(kbtypes.as_list(case.meta.get("anti_patterns"))),
        "action_conditions": kbtypes.as_list(info.get("action_conditions")),
        "related_runbooks": list(kbtypes.as_list(case.meta.get("related_runbooks"))),
    }


def runbook_action_material(ref, kb_dir=None):
    """仅按当前命中手册的登记文件名提取正文，兼容检索索引只带摘要的版本。"""
    import logging
    from ..kb.config import resolve_kb_dir

    info = kb_action_conditions(ref)
    sections = {**(ref.meta.get("sections") or {}), **ref.sections}
    step = sections.get("步骤") or sections.get("操作步骤") or ref.meta.get("steps")
    if step and info.get("action_conditions"):
        return {**info, "action": step}
    kind = kbtypes.TYPED["runbook"]
    if not kind.id_ok(ref.short_id):
        return info
    root = (Path(kb_dir) if kb_dir else resolve_kb_dir(None)).resolve()
    rel = Path(ref.meta.get("file") or (kind.dir + "/" + ref.short_id + ".md"))
    if rel.is_absolute() or ".." in rel.parts or rel.parts[:1] != (kind.dir,) or rel.name != ref.short_id + ".md":
        return info
    path = (root / rel).resolve()
    if not path.is_relative_to(root / kind.dir) or path.name != rel.name:
        return info
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {**info, "action": step} if step else info
    except (OSError, UnicodeError) as exc:
        logging.getLogger(__name__).warning("未能读取命中手册 %s（%s）", ref.short_id, type(exc).__name__)
        return info
    item, errors, _ = kbtypes.parse_item(raw, path, "runbook")
    if errors or item is None or item.id != ref.short_id:
        return info
    current = kb_action_conditions(item)
    return {**current, "action": item.sections.get("步骤") or item.sections.get("操作步骤") or ""}


def _kb_rows(ledger, item, catalog=None):
    from ..evidence import kb_policy

    rows = []
    for group in ("rules", "runbooks", "precedents"):
        for row in ledger.kb_hits.get(group, ()):
            if not isinstance(row, Mapping) or not isinstance(row.get("id"), str) or not row["id"] or row.get("docset"):
                continue
            row = kb_policy._source(row, catalog)
            if not current_source(row, ledger):
                continue
            if group == "precedents" and (row.get("conclusion") != "已确认" or row.get("superseded")):
                continue
            raw = row.get("rule") or row.get("action") or row.get("steps") or ""
            body = "。".join(s for s in kb_policy._parts(raw) if isinstance(s, str))
            scope = " ".join(str(row.get(k) or "") for k in ("title", "distinguishing_evidence", "signals"))
            if _kb_matches(item, row, scope + " " + body):
                order = 0 if group == "rules" and kb_policy._mandatory(row) else 1
                rows.append((order, row, body))
    return sorted(rows, key=lambda entry: entry[0])


def _kb_matches(item, row, description):
    from ..evidence import grounding, kb_policy

    facts = grounding.item_text(item).lower()
    if kb_policy._contradicts(description.lower(), facts, facts):
        return False
    # 带限定对象的条目只能应用于本次同一对象。
    declared = [*kb_policy._parts(row.get("objects")), *_question_tables(description)]
    if declared and not all(grounding.supports_action_target(str(obj), [item]) for obj in declared):
        return False
    if any(not grounding.supports_action_target(obj, [item]) for obj in grounding.identifiers(description)):
        return False
    if item.source == "triage.lock_chain":
        if re.search(r"空闲事务|事务内空闲|idle in transaction", description, re.I) and root_state(item) != "idle in transaction":
            return False
        return bool(_LOCK_SYMPTOM.search(description) or re.search(r"空闲事务|事务内空闲|idle in transaction", description, re.I))
    if item.source == "sqltune.plan":
        return bool(declared or re.search(r"查询|执行计划|扫描|排序|过滤", description))
    if item.source in (running_sql.SOURCE, running_mem.SOURCE, cpu_rank.SESSION_SOURCE, *replication.SOURCES,
                       *session_mix.SOURCES, *conn_mix.SOURCES, *stats_skew.SOURCES):
        return False  # 只给复查执行计划的观察项，知识库处置不在首诊直接绑定到仍在执行的会话上。
    return bool(re.search(r"高频|调用|提交频次|小事务", description))


def _lock_knowledge(item, base, text):
    if base.role == "根治":
        return base if re.search(r"(?:收短|缩短).{0,4}事务", text) else None
    if re.search(r"(?:先|优先)由应用侧处理(?:持锁)?事务", text):
        return base
    if root_state(item) != "idle in transaction" or not re.search(r"应用|连接池", text):
        return None
    methods = ((r"(?:回收|归还|释放).{0,8}连接", "回收对应的空闲连接"),
               (r"回滚.{0,8}事务", "回滚该事务"))
    operations = [label for pattern, label in methods if re.search(pattern, text)]
    if not operations:
        return None
    return replace(base, text=f"核对持锁会话 {base.target} 的业务归属，经业务确认后由应用侧" + "，并".join(operations) + "。")


def _knowledge_action(item, base, row, body):
    from ..evidence import action_policy, grounding, kb_policy

    clauses = [c for c in kb_policy._SPLIT.split(body) if c and not kb_policy._prohibition(c)]
    # 仅投影能逐项绑定到本根因的做法。未知前提、历史审批和 DBA 中断不授予操作权限。
    if any(re.search(r"若|如果|仅当|只有|除非|已获批|仅限", c) for c in clauses):
        return None
    text = " ".join(clauses)
    if base.kind == "应用侧处理":
        base = _lock_knowledge(item, base, text)
        if base is None:
            return None
    elif item.source == "sqltune.plan" and "收集统计信息" in action_policy.text_operations(text):
        base = _action(item, base.target, "收集统计信息", f"在测试库收集 {base.target} 的统计信息，用原查询重看执行计划。",
                       "用相同绑定值对照估算行数和实际行数。", "收集统计信息消耗资源，也可能改变其他查询的计划。",
                       approval="需要且待审批")
    elif (item.source == "triage.sql_delta" and "合并小事务" in action_policy.text_operations(text) and
          re.search(r"逐条提交|逐行提交|高频小事务", item.summary)):
        base = _action(item, base.target, "合并小事务", f"请应用负责人按业务一致性边界合并语句 {base.target} 的小事务提交。",
                       "在相同业务量下比较提交次数、语句累计耗时及单次耗时。",
                       "批次过大会延长持锁时间，并增加单次回滚代价。", executor="应用侧", approval="需要且待审批", role="根治")
    elif base.kind == "建索引" and "建索引" in action_policy.text_operations(text):
        specs = (*grounding._INDEX_COLUMNS.finditer(body), *grounding.proposed_indexes(body))
        if any(spec["table"].lower() != base.target.lower() or f"({spec['columns']})".lower() not in base.text.lower()
               for spec in specs):
            return None
    else:
        return None
    conditions = tuple(part for part in kb_policy._parts(row.get("action_conditions"))
                       if isinstance(part, str) and not kb_policy._ends_session(part))
    return replace(base, kb_ref_id=row["id"], kb_conditions=conditions)


def _permitted(action, rows):
    from ..evidence import action_policy, kb_policy

    if any(action_policy.field_errors(action)):
        return False
    for _, row, body in rows:
        forbidden = [c for c in kb_policy._SPLIT.split(body) if kb_policy._prohibition(c)]
        forbidden.extend(kb_policy._parts(row.get("anti_patterns")))
        if any(action.kind in action_policy.text_operations(kb_policy._NOISE.sub("", c))
               or kb_policy._action_matches(c, action.text) for c in forbidden if isinstance(c, str)):
            return False
    return True


def _action_options(item, base, rows, extra=()):
    cleanup = vacuum_root.actions(item)
    if cleanup:   # 自动清理根会话:止血 + 根治两项;不补事务边界,也不套知识库里应用侧释放锁的做法
        yield base
        yield from cleanup[1:]
        return
    if lock_hot.rotating(item):   # 高频短事务排队:降并发止血 + 消除热点根治;不补事务边界,不套知识库里释放根会话锁的做法
        yield base
        yield from extra
        return
    bases = [base, *extra]
    state = root_state(item)
    if state in ("active", "idle in transaction") and base.kind == "应用侧处理" and not lock_dup.duplicate_statement(item):
        boundary = ("将可独立的耗时步骤移至事务外，在保持业务原子性的前提下缩短持锁区间。"
                    if state == "active" else "缩短持锁区间，确保业务完成时提交、异常退出时回滚。")
        bases.append(_action(
            item, base.target, "应用侧处理",
            f"请应用负责人核对持锁会话 {base.target} 对应请求的事务边界，" + boundary,
            "在测试环境覆盖正常和异常退出，确认请求结束时事务也已结束，再复查同业务的阻塞链。",
            "调整事务边界须保持业务操作的原子性，经测试和发布审批后实施。",
            executor="应用侧", approval="需要且待审批", role="根治"))
    for proposal in bases:
        matches = [option for _, row, body in rows if (option := _knowledge_action(item, proposal, row, body))]
        yield from matches or [proposal]


def _cpu_urgent(item, base, roots, by_id):
    """同一语句同时是此刻 CPU 集中的那条(cpu_rank 候选):成立的建索引排到 P0 止血,测试库验证后走变更在线建。"""
    if base.kind != "建索引" or base.priority == "P0":
        return base
    cpu = [by_id[r["candidate_id"]] for r in roots if by_id[r["candidate_id"]].source == cpu_rank.SESSION_SOURCE]
    return plan_actions.urgent(base, base.target) if any(plan_actions.same_statement(item, c) for c in cpu) else base


def action_candidates(ledger):
    """在本次台账中生成可直接采用的处置。重新读取合入分支的台账即可看到新的直接证据。"""
    from ..evidence.ledger import EvidenceLedger, from_triage_pack

    topics = getattr(ledger, "topics", None)      # 巡检的画像主题:台账与首诊包都带;诊断为 None
    if not isinstance(ledger, EvidenceLedger):
        ledger = from_triage_pack(ledger, query_text=ledger.query_text)
    evidence = [item for item in ledger.items if _current_record(item, ledger)]
    roots = candidate_causes(evidence, query_text=ledger.query_text, eval_window=ledger.eval_window, topics=topics)
    by_id = ledger.by_id()
    result = []
    for root in roots:
        item = by_id[root["candidate_id"]]
        base = _base_action(item, ledger.query_text, evidence)
        if base is None:
            continue
        base = _cpu_urgent(item, base, roots, by_id)
        rows = _kb_rows(ledger, item)
        # 自动清理、高频短事务排队不给断开的后备(结束根会话无用)
        fallbacks = [] if vacuum_root.kind(item) or lock_hot.rotating(item) else fallback_options(item, rows)
        manual = None if fallbacks else manual_fallback(item, rows)   # 事务内空闲的根会话:内置的 DBA 人工结束后备
        codes = {"应用侧处理": "APP", "复查观察": "CHECK", "建索引": "IDX", "收集统计信息": "STATS", "合并小事务": "BATCH",
                 "改语句": "SQL", "调参数": "GUC"}
        extra = _extra_options(item, evidence, ledger.query_text)
        seen = set()
        for action in _action_options(item, base, rows, extra):
            code = vacuum_root.action_code(item, action) or f"A-{item.id}-{codes[action.kind]}"
            if action.role == "根治" and action.kind == "应用侧处理":
                code += "-XACT"
            if action.kb_ref_id:
                code += "-" + action.kb_ref_id
            if code not in seen and _permitted(action, rows):
                choice = {"candidate_id": code, "cause_candidate_id": item.id, "action": action.to_dict()}
                if fallbacks and action.role == "止血" and action.kind == "应用侧处理":
                    choice["conditional_fallbacks"] = fallbacks
                elif manual and action.role == "止血" and action.kind == "应用侧处理":
                    choice["manual_fallback"] = manual
                result.append(choice)
                seen.add(code)
        ddl = queued_ddl_action(item)   # 直接等根会话的是排队中的排他 DDL:先由 DBA 取消它(默认模板排在根会话止血前)
        if ddl and _permitted(ddl, rows):
            result.append({"candidate_id": f"A-{item.id}-{QUEUED_DDL_CODE}", "cause_candidate_id": item.id,
                           "action": ddl.to_dict(), "queued_ddl": True})
    return result
