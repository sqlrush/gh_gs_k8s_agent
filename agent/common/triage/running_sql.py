"""首诊实时采样里「此刻还在执行、已经跑了很久、主要在等磁盘读写」的业务语句。

**为什么要有这一项。** 大结果集整体排序这类长语句会把排序段写满临时文件、打满磁盘;用户问「谁在读写」时,
首诊原先停在「采样不足以建立因果联系」—— 候选根因只认阻塞链、执行计划和窗口增量,而语句级累计值要等语句结束才计入,
还在跑的语句在 Top SQL 里一行都没有。它其实就在首诊已经取到的会话采样(emergency.snapshot_capture)里:
state=active、query_sec 远超长语句门槛、wait_status=wait io。

**取数不加白名单脚本。** 首轮的会话采样就是 emergency.snapshot_capture;发现已跑很久的业务语句时,
在首诊总时限内用同一条脚本隔 1 秒再采两次,数一数它每次在等什么 —— 生产环境禁止查询 ASP 内存视图,
落表的 gs_asp 又要等内存写满才落,单条语句此刻的等待分布只能这样现采。
三次里磁盘读写没过半、但再采两次仍可能过半的(如一次读盘、两次在算),补采到五次再判:
以读盘为主、偶尔在算的语句(约一成时间在算),三次里恰好两次落在算的那几秒约有 4%,只采三次会把它漏掉。

**哪些不算。**
  · 后台线程(client_connection=0:autovacuum、WLM、WDR 快照线程等)与空闲 / 事务内空闲的会话;
  · 等锁的会话 —— 耗时花在锁上,归阻塞链(lock_chain)管;
  · 执行时长没到门槛的:门槛与 gaussdb-health「执行中的长 SQL」(thresholds.running_sql_notice)同一档,
    同一条语句两处结论不该不同(单测核对两边相等);
  · GRMP 自己的会话与内核 / 平台账号的语句:采样脚本已排除执行它的那条连接(pg_backend_pid),
    中间件连接池里其余连接执行的诊断查询只碰系统视图或中间件 schema,按 common/syssql 的口径(与 Top SQL、
    health 的执行中长 SQL 同一套)认作非业务排除,平台运维账号(rdsAdmin 等)的会话一并排除;
  · 采样里磁盘读写没有过半的(主要在算或在等别的);补采后仍按全部采样过半判,摘要照实写各次的等待分布。
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import syssql
from ..grmp.values import as_int
from .dispatch import _extract_sql_objects

SOURCE = "triage.running_sql"
METRIC = "running_sql_io"
CANDIDATE_TITLE = "长时间执行的语句以磁盘读写等待为主"
# 与 gaussdb-health thresholds.Thresholds.running_sql_notice 同一档(5 分钟):跑这么久的语句在 OLTP 里已经反常。
RUNNING_SQL_NOTICE_S = 5 * 60
# 同一条语句先采几次(含首轮那次)、间隔多久。采样之间至少隔 1 秒,等待事件才可能换一种。
SAMPLES = 3
SAMPLE_INTERVAL_S = 1.0
# 前 SAMPLES 次里磁盘读写没过半、补采仍可能过半的,最多采到这么多次再判(多花至多 2 秒,在首诊时限内)。
SAMPLES_MAX = 5
# 首诊摘要只有 2 KB:同一语句的多个会话并成一条,最多列这么多条语句。
MAX_ITEMS = 3
# emergency.snapshot_capture 的 query_sample 截取的字符数;不到这么长说明正文是全的。
QUERY_SAMPLE_CHARS = 160
QUERY_BRIEF_CHARS = 120

_IO_STATUS = frozenset({"wait io"})
# IO 类等待事件:数据文件与临时文件(排序 / 哈希落盘)的读写。
_IO_EVENT = re.compile(r"^(?:DataFile|BufFile)[A-Za-z]+$")
# 所问现象明确指向别的资源且没提磁盘读写时,长时间读写的语句不作候选。例如问 CPU 高时,
# 大部分时间在读盘的长语句恰恰不是 CPU 的来源;锁、连接、复制、清理、内存类的问题各有各的线索。
_IO_SYMPTOM = re.compile(r"(?<![a-z])i/?o(?![a-z])|磁盘|读写|读盘|写盘|临时文件|落盘|iowait", re.I)
_OTHER_SYMPTOM = re.compile(
    r"(?<![a-z])cpu(?![a-z])|内存|memory|(?<![a-z])oom(?![a-z])|连接数|拿不到连接|连接池|锁|阻塞|堵|"
    r"备库|主备|复制|自动清理|autovacuum|vacuum|死元组|膨胀", re.I)


def relevant(query_text: str) -> bool:
    """所问现象与磁盘读写有关,或没有点名别的资源。"""
    text = query_text or ""
    return io_named(text) or not _OTHER_SYMPTOM.search(text)


def io_named(text: str) -> bool:
    """原话明确点到了磁盘读写(不含「没点名别的资源」的兜底)。巡检画像只认点名的说法。"""
    return bool(_IO_SYMPTOM.search(text or ""))


def wait_class(row: Mapping[str, Any]) -> str:
    """一次采样里这个会话在干什么:lock / io / cpu / other。"""
    status = str(row.get("wait_status") or "").strip().lower()
    event = str(row.get("wait_event") or "").strip()
    if str(row.get("block_sessionid") or "0").strip() not in ("", "0") or status == "acquire lock":
        return "lock"
    if status in _IO_STATUS or status.endswith("write file") or _IO_EVENT.match(event):
        return "io"
    if status in ("", "none") and event.lower() in ("", "none"):
        return "cpu"
    return "other"


def _label(row: Mapping[str, Any]) -> str:
    kind = wait_class(row)
    if kind == "cpu":
        return "CPU"
    event = str(row.get("wait_event") or "").strip()
    return event if event and event.lower() != "none" else str(row.get("wait_status") or "").strip()


def _query_secs(row: Mapping[str, Any]) -> Optional[int]:
    """语句已执行的秒数。取数异常(非数字)的行判不了时长,返回 None 由调用方跳过,不当成 0 秒。"""
    try:
        return as_int(row.get("query_sec"))
    except (TypeError, ValueError):
        return None


def _sql_id(row: Mapping[str, Any]) -> str:
    sid = str(row.get("unique_sql_id") or "").strip()
    return "" if sid in ("", "0") else sid


def long_running(rows: Sequence[Mapping[str, Any]], floor: int = RUNNING_SQL_NOTICE_S) -> List[Mapping[str, Any]]:
    """首轮采样里已执行超过门槛、没在等锁的前台业务语句,按已执行时长降序。"""
    picked = []
    for row in rows:
        secs = _query_secs(row)
        if (str(row.get("client_connection")) != "1" or row.get("state") != "active" or wait_class(row) == "lock"
                or secs is None or secs < floor):
            continue
        picked.append(row)
    screening = syssql.screen(picked, sql_id=lambda r: _sql_id(r) or "pid %s" % r.get("pid"),
                              text=lambda r: r.get("query_sample"), shown_chars=QUERY_SAMPLE_CHARS,
                              user=lambda r: r.get("usename"))
    # 截断的正文里一个对象都看不到的(FROM 在截掉的那半)照 syssql 的口径保留;看得到的只有系统对象的已按非业务排除。
    kept = [*screening.kept, *screening.unresolved_rows]
    return sorted(kept, key=lambda r: -(_query_secs(r) or 0))


def _same_execution(first: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
    # 同一会话、同一语句,且语句开始时间没变(已执行秒数只增不减,取整差 1 秒以内)。
    if any(str(first.get(k) or "") != str(row.get(k) or "") for k in ("pid", "sessionid", "unique_sql_id")):
        return False
    then, now = _query_secs(first), _query_secs(row)
    return then is not None and now is not None and now >= then - 1


def _io_count(seen: Sequence[Mapping[str, Any]]) -> int:
    return sum(wait_class(r) == "io" for r in seen)


def _settled(seen: Sequence[Mapping[str, Any]], most: int) -> bool:
    """已能下结论:磁盘读写已过半,或已采满 most 次,或余下几次全在等磁盘读写也过不了半。"""
    io, n = _io_count(seen), len(seen)
    return io * 2 > n or n >= most or (io + most - n) * 2 <= most


def _track(first: Mapping[str, Any], series: Sequence[Sequence[Mapping[str, Any]]], base: int, most: int,
           ) -> Optional[Tuple[List[Mapping[str, Any]], bool]]:
    """沿各次采样跟住同一次执行,采满 base 次后一能下结论就停(之后为别的语句补采的几次不算它的)。

    返回 (它在各次采样里的行, 是否已能下结论);中途结束(某次采样里没有它)的不算「此刻正在执行」,返回 None。
    """
    seen: List[Mapping[str, Any]] = []
    for rows in series:
        row = next((r for r in rows if _same_execution(first, r)), None)
        if row is None:
            return None
        seen.append(row)
        if len(seen) >= base and _settled(seen, most):
            return seen, True
    return seen, False


def _pending(first: Mapping[str, Any], series: Sequence[Sequence[Mapping[str, Any]]], base: int, most: int) -> bool:
    tracked = _track(first, series, base, most)
    return tracked is not None and not tracked[1]


def _follow(first: Mapping[str, Any], series: Sequence[Sequence[Mapping[str, Any]]], base: int = SAMPLES,
            most: int = SAMPLES_MAX) -> Optional[Dict[str, Any]]:
    """同一次执行在各次采样里的等待,磁盘读写过半的返回它的代表行与等待分布。"""
    tracked = _track(first, series, base, most)
    if tracked is None:
        return None
    seen = tracked[0]
    io = _io_count(seen)
    if io * 2 <= len(seen):
        return None
    counts: Dict[str, int] = {}
    for r in seen:
        counts[_label(r)] = counts.get(_label(r), 0) + 1
    return {"row": seen[-1], "samples": len(seen), "io": io, "waits": counts}


# 等待事件名的白话:摘要里照写事件名(机制要引用原名),后面补一句各是在读写什么。
_WAIT_MEANING = (("读写临时文件（排序 / 哈希落盘）", ("BufFileRead", "BufFileWrite")),
                 ("读数据文件", ("DataFileRead",)), ("写数据文件", ("DataFileWrite",)))


def _wait_gloss(names: Sequence[str]) -> str:
    parts = []
    for meaning, events in _WAIT_MEANING:
        hit = [event for event in events if event in names]
        if hit:
            parts.append("%s 是%s" % ("、".join(hit), meaning))
    return "；" + "，".join(parts) if parts else ""


def _summary(head: Dict[str, Any], others: int) -> str:
    row = head["row"]
    who = "，".join(str(row.get(k)) for k in ("app_name", "usename") if str(row.get(k) or "").strip())
    sid = _sql_id(row)
    waits = "、".join("%s %d 次" % (name, n) for name, n in sorted(head["waits"].items(), key=lambda kv: (-kv[1], kv[0])))
    waits += _wait_gloss(tuple(head["waits"]))
    query = " ".join(str(row.get("query_sample") or "").split())
    if len(query) > QUERY_BRIEF_CHARS:
        query = query[:QUERY_BRIEF_CHARS] + "…"
    text = "会话 pid=%s%s的语句%s已执行 %d 秒仍未结束（长语句门槛 %d 秒），%d 次采样中 %d 次在等待磁盘读写（%s）" % (
        row.get("pid"), "（%s）" % who if who else " ", " %s " % sid if sid else "", _query_secs(row) or 0,
        RUNNING_SQL_NOTICE_S, head["samples"], head["io"], waits)
    if others:
        text += "，另有 %d 个会话在执行同一语句且同样以磁盘读写为主" % others
    return text + ("，语句 " + query if query else "")


def _group(found: Sequence[Dict[str, Any]]) -> Tuple[Dict[str, Any], ...]:
    """同一语句(unique_sql_id)的多个会话并成一条,以已执行最久的那个会话为代表;没有语句编号的各算一条。"""
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for rec in found:
        key = _sql_id(rec["row"]) or "pid:%s" % rec["row"].get("pid")
        groups.setdefault(key, []).append(rec)
    items = []
    for recs in list(groups.values())[:MAX_ITEMS]:
        head = recs[0]
        row = head["row"]
        objects = tuple(x for x in (str(row.get("pid") or ""), _sql_id(row)) if x)
        items.append({
            "summary": _summary(head, len(recs) - 1), "metric": METRIC, "value": _query_secs(row),
            "objects": objects + tuple(o for o in _extract_sql_objects(str(row.get("query_sample") or ""))
                                       if o not in objects),
        })
    return tuple(items)


def observe(first_rows: Sequence[Mapping[str, Any]], resample: Callable[[], Optional[Sequence[Mapping[str, Any]]]],
            *, deadline: float, samples: Optional[int] = None, max_samples: Optional[int] = None,
            interval_s: Optional[float] = None, clock: Callable[[], float] = time.monotonic,
            sleep: Callable[[float], None] = time.sleep) -> Tuple[Dict[str, Any], ...]:
    """首轮采样里的长语句再跟采几次,返回以磁盘读写为主的那些(TriageEvidence 的字段)。

    先采满 samples 次(默认 SAMPLES);还有语句没法下结论(磁盘读写没过半、补采仍可能过半)时
    接着补采,最多到 max_samples 次(默认 SAMPLES_MAX)。已经结束的语句不再为它补采。
    resample 返回 None 表示这次没采到(超时、脚本不可用 —— 原因已由调用方记进单项降级),
    此时按已有的几次判断,摘要里写明实际采了几次。
    """
    picked = long_running(first_rows)
    if not picked:
        return ()
    base = SAMPLES if samples is None else samples
    most = max(base, SAMPLES_MAX if max_samples is None else max_samples)
    gap = SAMPLE_INTERVAL_S if interval_s is None else interval_s
    series = [list(first_rows)]
    while clock() + gap < deadline and any(_pending(row, series, base, most) for row in picked):
        sleep(gap)
        rows = resample()
        if rows is None:
            break
        series.append(list(rows))
    found = [rec for rec in (_follow(row, series, base, most) for row in picked) if rec is not None]
    return _group(found)


# ---------------------------------------------------------------- 处置文字

_OWNER = re.compile(r"会话 pid=\d+（([a-z][a-z0-9_-]*)", re.I | re.ASCII)
_READ_ONLY = re.compile(r"^\s*(?:select|with)\b(?![^;]*\bfor\s+(?:update|share)\b)(?![^;]*\binto\b)", re.I)


def app_name(item: Any) -> str:
    """证据摘要里「会话 pid=…（应用名」的应用名;没有就空。"""
    match = _OWNER.search(item.summary)
    return match[1] if match else ""


def owner(item: Any) -> str:
    """证据摘要里「会话 pid=…（应用名」的应用名对应的负责人;没有应用名就笼统写「应用负责人」。"""
    app = app_name(item)
    return "%s 的负责人" % app if app else "应用负责人"


def read_only(item: Any) -> bool:
    query = item.summary.rpartition("，语句 ")[2]
    return bool(_READ_ONLY.match(query))


def cancel_text(item: Any, skewed_table: str = "") -> str:
    """skewed_table:该语句读的表统计信息严重失真(stats_skew),取消理由按统计失真写。"""
    sid = item.objects[1] if len(item.objects) > 1 and item.objects[1].isdigit() else ""
    reason = "：它读的 %s 统计信息与实际严重不符，这次执行按失真的计划在跑" % skewed_table if skewed_table else ""
    return "请%s确认这次执行可以中断后，由应用侧取消会话 pid=%s 正在执行的%s%s。" % (
        owner(item), item.objects[0], "语句 " + sid if sid else "这条语句", reason)


def cancel_risk(item: Any, skewed_table: str = "") -> str:
    if skewed_table:   # 统计失真:重跑条件是统计收集完成,不是改成分批
        head = "该语句只读，取消不改数据；这次执行的结果作废" if read_only(item) else "取消后该语句已做的修改随之撤销"
        return "%s，等 %s 的统计信息收集完成后再重跑，重跑的执行才会用新计划。" % (head, skewed_table)
    if read_only(item):
        again = "改成分批后在低峰重跑" if spills(item) else "在低峰重跑"
        return "该语句只读，取消不改数据；这次执行的结果作废，需要时%s。" % again
    return "取消后该语句已做的修改随之撤销，需要时在低峰重跑。"


CANCEL_VERIFY = "该会话的语句已结束，磁盘读写随之回落，其他业务语句的耗时恢复。"


def spills(item: Any) -> bool:
    """摘要里有读写临时文件的等待(BufFileRead / BufFileWrite,排序 / 哈希落盘)。"""
    return "BufFile" in str(getattr(item, "summary", "") or "")


def cancel_verify(item: Any) -> str:
    """只读、且有落盘读数的语句补一句:它写的临时文件(排序 / 哈希落盘)随语句结束释放(v1.7.8:原先只看只读,
    没有落盘读数也照写)。"""
    if read_only(item) and spills(item):
        return "该会话的语句已结束（语句结束后它的临时文件随即释放），磁盘读写随之回落，其他业务语句的耗时恢复。"
    return CANCEL_VERIFY


def rewrite_text(item: Any) -> str:
    return ("请%s改写这条语句的执行方式：按时间段或账号段分批执行，让每批的排序能在内存里完成，或把排序交给下游，"
            "并安排在业务低峰。" % owner(item))


REWRITE_VERIFY = "分批后单批的执行计划不再有大排序写临时文件，执行期间磁盘读写不再打满。"
# 会话级 work_mem 写在风险里(正文写调参会与「改语句」类别冲突),只动这条语句的会话,不改实例级参数。
REWRITE_RISK = ("分批会拉长整体执行时间，需要应用侧调整调度与结果合并；单批仍需较大排序时，只在该会话上调大 work_mem，"
                "不改实例级参数。")
