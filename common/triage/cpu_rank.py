"""问 CPU 时首诊按 CPU 时间挑语句。

累计榜按总耗时排时，排第一的常是耗时大多花在数据 IO 上的大查询；问 CPU 高时定向查证和计划若都去查它，
真正吃 CPU 的语句就进不了视野。现在问题里提到 CPU 时：
  · **此刻的 CPU 归属**：首诊已有的会话采样(emergency.snapshot_capture)再隔 1 秒补采两次，
    数各语句在 CPU 上运行(没有等待事件)的前台业务会话个次。这是「现在谁在吃 CPU」的直接读数 ——
    累计榜从统计重置累计到现在，刚上线、刚冲高的高频语句会被摊平，按 CPU 时间排也排不上；
    在 CPU 上的会话集中在一条语句时记一条证据，作候选根因，定向查证也先查它；
  · **按 CPU 时间排**：有窗口对比(快照对)时按窗口内 CPU 排(sql_delta);没有时多取一份按 CPU 时间排的
    topsql.top_sql(与 topsql.py --by cpu 同一排序表达式，只算 cpu_time，不含数据 IO 和等待)，
    累计榜的排序和占比按它；老白名单没有 cpu_time 列时照旧按总耗时；
  · **对照**：按总耗时排第一、却主要耗在数据 IO 上的语句，记一条对照证据，写清它的 CPU 与数据 IO 各占多少，
    以及它在会话采样里有几个次在等磁盘读写 —— 回答「停掉它能不能降 CPU」要用到。对照挂在 CPU 候选上进写作素材，
    本身不挂对象(语句号写在摘要里)：证据门不许一个候选借另一个对象的记录当条件，它也不该被当成任何候选的确证依据。
不加白名单脚本：会话采样与累计榜都是首诊原有的两条脚本。
"""
from __future__ import annotations

import re
import time
from collections import Counter
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import syssql
from ..grmp.safe_call import safe_run
from . import running_sql
from .dispatch import _extract_sql_objects
from .sql_delta import is_maintenance_sql, is_txn_control

TOP_SQL_SCRIPT = "topsql.top_sql"
TASK = "topsql.top_sql_cpu"
CPU_ORDER = "cpu_time DESC"                 # 与 skills/gaussdb-topsql/scripts/topsql.py 的 --by cpu 一致
TOP_LIMIT = 15
CONTRAST_SOURCE = "triage.top_sql_io"
CONTRAST_METRIC = "sql_io_share_pct"
IO_DOMINANT_PCT = 50.0                      # 数据 IO 超过总耗时一半才算「主要耗在 IO」
SESSION_SOURCE = "triage.cpu_sessions"
SESSION_METRIC = "cpu_session_share_pct"
CANDIDATE_TITLE = "此刻在 CPU 上运行的会话集中在同一条语句"
SAMPLES = 3                                 # 含首轮那次;间隔沿用 running_sql.SAMPLE_INTERVAL_S
MIN_ON_CPU = 6                              # 各次合计在 CPU 上的前台业务会话不到这么多个次:CPU 不忙,不归因
LEADER_PCT = 30.0                           # 头号语句占不到这么多:CPU 分散在多条语句,不单独指认
QUERY_BRIEF_CHARS = 120
BASIS = "此刻的会话采样里，在 CPU 上运行的会话大多在执行这条语句。"
THROTTLE_VERIFY = "在 CPU 上执行该语句的会话数回落，实例 CPU 使用率随之下降。"
THROTTLE_RISK = "限流或拉长刷新间隔会让部分请求变慢、页面数据刷新不及时，需要业务确认可以接受。"
PLAN_VERIFY = "计划里每次读取的行数与返回行数相近，或已经有改写方案。"
PLAN_RISK = "只读核查，不影响业务。"
_QUESTION = re.compile(r"cpu|处理器", re.I)
# 「CPU 不高但很慢」「不是 CPU 的问题」这类说法排除掉 CPU,不按 CPU 挑语句
_NEGATED = re.compile(r"(?:不是|并非)\s*(?:cpu|处理器)|(?:与|跟|和)\s*(?:cpu|处理器)\s*(?:无关|没关系)"
                      r"|(?:cpu|处理器)\s*(?:使用率|利用率|占用率?)?\s*(?:并?不高|不忙|正常|很低|偏低|没满|没有?打满|不算高)", re.I)


# 「变慢」类问法(v1.6.2):不点名 CPU 时也看此刻在 CPU 上的会话是否集中在一条语句,但只用首轮那一次采样、不补采,
# 不多调中间件、不加耗时。只认整体变慢的说法;「卡住」「超时」多半是在等(锁、提交),不在此列。
_SLOW = re.compile(r"变慢|越来越慢|慢了|很慢|明显慢|都慢|特别慢|慢得", re.I)


def relevant(question: str) -> bool:
    return bool(_QUESTION.search(_NEGATED.sub("", question or "")))


def slow_question(question: str) -> bool:
    """问的是整体变慢、没点名 CPU 的问法(只用首轮会话采样做归属)。"""
    return bool(_SLOW.search(question or "")) and not relevant(question)


def task(runner: Any) -> Callable[[], Any]:
    return lambda: safe_run(runner, TOP_SQL_SCRIPT, {"order": CPU_ORDER, "limit": TOP_LIMIT})


def _sec(row: Mapping[str, Any], key: str) -> Optional[float]:
    try:
        return float(row.get(key))
    except (TypeError, ValueError):
        return None


def _sid(row: Mapping[str, Any]) -> str:
    return str(row.get("unique_sql_id") or row.get("sql_id") or "").strip()


def complete(rows: Sequence[Mapping[str, Any]]) -> Tuple[Mapping[str, Any], ...]:
    """按 CPU 排的榜只在每行都带 CPU 时间时可用(老白名单不带)。"""
    rows = tuple(r for r in rows if isinstance(r, Mapping))
    return rows if rows and all(_sec(r, "cpu_sec") is not None for r in rows) else ()


def _business(rows: Sequence[Mapping[str, Any]]):
    """去掉运维语句与事务控制(COMMIT 等,慢提交除外)。"""
    return [r for r in rows if not is_maintenance_sql(str(r.get("query") or ""))
            and not is_txn_control(str(r.get("query") or ""), _sec(r, "avg_ms"), _sec(r, "calls"))]


# ---------------------------------------------------------------- 此刻的 CPU 归属(会话采样)

def sample_series(first: Sequence[Mapping[str, Any]], resample: Callable[[], Optional[Sequence[Mapping[str, Any]]]],
                  *, deadline: float, clock: Callable[[], float] = time.monotonic,
                  sleep: Callable[[float], None] = time.sleep) -> List[List[Mapping[str, Any]]]:
    """首轮采样之后在时限内再补采,凑满 SAMPLES 次;某次没采到就按已有的几次。"""
    series = [list(first)]
    gap = running_sql.SAMPLE_INTERVAL_S
    while len(series) < SAMPLES and clock() + gap < deadline:
        sleep(gap)
        rows = resample()
        if rows is None:
            break
        series.append(list(rows))
    return series


def _on_cpu(rows: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    picked = [r for r in rows if str(r.get("client_connection")) == "1" and r.get("state") == "active"
              and running_sql.wait_class(r) == "cpu" and _sid(r) not in ("", "0")]
    screening = syssql.screen(picked, sql_id=_sid, text=lambda r: r.get("query_sample"),
                              shown_chars=running_sql.QUERY_SAMPLE_CHARS, user=lambda r: r.get("usename"))
    return [*screening.kept, *screening.unresolved_rows]


def _brief(query: str) -> str:
    query = " ".join(str(query or "").split())
    return query[:QUERY_BRIEF_CHARS] + "…" if len(query) > QUERY_BRIEF_CHARS else query


SKIPPED_COHORT = "是拼常量的那一拨，已单列"
SKIPPED_CALLERS = "是拼常量的那一拨或在过程调用里等自治事务返回的调用方（没有等待事件，但不在吃 CPU），已单列"


def session_evidence(series: Sequence[Sequence[Mapping[str, Any]]],
                     exclude: Optional[Callable[[Mapping[str, Any]], bool]] = None,
                     skipped_label: str = SKIPPED_COHORT) -> Tuple[Dict[str, Any], ...]:
    """在 CPU 上的会话集中在一条语句时,返回它的证据字段(objects 首项是语句号)。
    exclude(v1.6.2):拼常量那一拨(session_mix.cohort_filter)每个会话一条语句,不计入分母 —— 它已单列候选,
    算进来会把真正集中的那条语句的占比摊薄到门槛以下。"""
    every = [row for rows in series for row in _on_cpu(rows)]
    on_cpu = [row for row in every if not (exclude and exclude(row))]
    skipped = len(every) - len(on_cpu)
    counts = Counter(_sid(r) for r in on_cpu)
    if len(on_cpu) < MIN_ON_CPU or not counts:
        return ()
    sid, hits = counts.most_common(1)[0]
    share = round(hits * 100.0 / len(on_cpu), 1)
    if share < LEADER_PCT:
        return ()
    row = next(r for r in on_cpu if _sid(r) == sid)
    who = " / ".join(str(row.get(k)) for k in ("app_name", "usename") if str(row.get(k) or "").strip())
    summary = ("此刻 %d 次会话采样里，在 CPU 上运行（没有等待事件）的前台会话共 %d 个次%s，其中 %d 个次（%.1f%%）在执行语句 %s%s，"
               "CPU 耗时集中在这条语句；语句 %s") % (
        len(series), len(on_cpu), "（另有 %d 个次%s，不计入）" % (skipped, skipped_label) if skipped else "",
        hits, share, sid, "（%s）" % who if who else "", _brief(row.get("query_sample")))
    apps = tuple(dict.fromkeys(str(row.get(k)) for k in ("app_name", "usename") if str(row.get(k) or "").strip()))
    return ({"source": SESSION_SOURCE, "category": "sql", "metric": SESSION_METRIC, "value": share,
             "contribution_pct": share, "summary": summary,
             "objects": (sid, *apps, *_extract_sql_objects(str(row.get("query_sample") or "")))},)


def _sampled_io(series: Sequence[Sequence[Mapping[str, Any]]], sid: str) -> str:
    """它在同一批会话采样里的执行与等待;再给它在「在 CPU 上的前台会话个次」里的份额 —— 停掉它此刻最多省下的 CPU
    (按采样计),排除它时写成「占比小、不是主要来源」而不是「完全不占」。"""
    rows = [r for rows in series for r in rows if _sid(r) == sid and r.get("state") == "active"]
    io = sum(running_sql.wait_class(r) == "io" for r in rows)
    text = "；此刻 %d 次会话采样里它有 %d 个次在执行，其中 %d 个次在等磁盘读写" % (len(series), len(rows), io) if rows else ""
    on_cpu = [r for rows in series for r in _on_cpu(rows)]
    if not on_cpu:
        return text
    mine = sum(_sid(r) == sid for r in on_cpu)
    return text + ("；在 CPU 上运行的前台会话共 %d 个次，它占 %d 个次（%.1f%%）：停掉它，此刻的 CPU 最多省下约这一份"
                   "（按会话采样计）" % (len(on_cpu), mine, mine * 100.0 / len(on_cpu)))


def contrast(elapsed_rows: Sequence[Mapping[str, Any]], leader: str,
             series: Sequence[Sequence[Mapping[str, Any]]] = ()) -> Tuple[Dict[str, Any], ...]:
    """总耗时榜第一、不是 CPU 头号语句(leader)、且数据 IO 占它总耗时一半以上时,给一条对照证据的字段。"""
    elapsed = _business(elapsed_rows)
    if not elapsed or not leader:
        return ()
    top = elapsed[0]
    sid = _sid(top)
    total, cpu, io = (_sec(top, k) for k in ("total_sec", "cpu_sec", "io_sec"))
    if not sid or sid == leader or not total or cpu is None or io is None:
        return ()
    io_pct, cpu_pct = round(io / total * 100, 1), round(cpu / total * 100, 1)
    if io_pct < IO_DOMINANT_PCT:
        return ()
    # 两个百分比是它自身累计耗时里 IO / CPU 的比例,不是实例 CPU 的份额(那个在 _sampled_io 里按采样另给)
    summary = ("按累计耗时排第一的语句 %s 累计耗时 %.1f 秒，其中数据 IO %.1f 秒、CPU %.1f 秒"
               "（分别占它自身累计耗时的 %.1f%% / %.1f%%）%s；CPU 头号语句是 %s") % (
        sid, total, io, cpu, io_pct, cpu_pct, _sampled_io(series, sid), leader)
    # 不挂对象:对照只作 CPU 候选的背景随它进写作素材,不能当任何候选(包括它自己那条语句)的确证条件。
    return ({"source": CONTRAST_SOURCE, "category": "sql", "metric": CONTRAST_METRIC, "value": io_pct,
             "summary": summary},)


def leader(sessions: Sequence[Mapping[str, Any]], cpu_rows: Sequence[Mapping[str, Any]]) -> str:
    """此刻的 CPU 头号语句:会话采样优先,没有时用按 CPU 时间排的累计榜第一。"""
    if sessions:
        return str(sessions[0]["objects"][0])
    ranked = _business(cpu_rows)
    return _sid(ranked[0]) if ranked else ""


# ---------------------------------------------------------------- 处置文字

def owner(item: Any) -> str:
    app = next((o for o in item.objects[1:] if re.fullmatch(r"[a-z][a-z0-9_-]*", str(o), re.I | re.ASCII)
                and "." not in str(o)), "")
    return app + " 的负责人" if app else "应用负责人"


def throttle_text(item: Any) -> str:
    return "请%s降低语句 %s 的调用频率（如限流、拉长自动刷新间隔或加缓存），减少同时在执行它的会话数。" % (
        owner(item), item.objects[0])


def plan_text(item: Any) -> str:
    return "取语句 %s 的执行计划，核对它每次执行读取、排序的行数与返回行数是否相差悬殊。" % item.objects[0]
