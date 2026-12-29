"""压缩结论里一条发现怎么写(v1.7.9):台账实测 →「对象 + 读数」与对应的做法。

体检发现按发现代码写,根因按所引实测的来源写。做法只说先核对什么、由谁确认,涉及删槽、结束会话、改参数的都带上前提 ——
模型写的处置常有一百多字,放不进一行,截短又容易丢掉前提。没登记的代码按「对象 指标 读数」写,做法交给判断里的处置。
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Sequence, Tuple

from . import worsening
from .asked import _join as join, show
from .digest_text import tidy

WHOLE = "实例"                         # 体检条目的对象写「实例」时不带对象名


class Say(NamedTuple):
    fact: str
    action: str = ""


_LOCK = "先查阻塞链起点，与持锁会话的应用确认业务结果后再提交或回滚"
_MEMORY = "核对占用最高的会话在跑什么语句，与应用确认能否中断后再处理"
_SLOT = "先确认 {obj} 的下游是否还在使用：在用就恢复消费，确认停用后经审批再删槽"
_IDLE = "联系会话 {obj} 所属应用核对业务结果，再决定提交或回滚，并检查事务超时设置"
SYNC_ACTION = "恢复同步备并确认重回同步状态；临时降低同步级别须先评估数据丢失风险并经审批"
CODES: Mapping[str, Say] = {
    "WAL_SLOT_INACTIVE": Say("{metric} {value}", _SLOT),
    "WAL_SLOT_LAG": Say("{metric} {value}", _SLOT),
    "ARCHIVE_LAG": Say("{obj} 归档落后 {value}", "检查归档目标端空间、网络和归档报错，追平后补做全量备份；追平前不要手工清理 xlog"),
    "XACT_IDLE": Say("会话 {obj} 空闲事务已持续 {value}", _IDLE),
    "XACT_LONG": Say("会话 {obj} 的事务已运行 {value}", "与会话 {obj} 所属应用确认语句进度和业务影响，再决定是否中断"),
    "LOCK_ROOT_IDLE_XACT": Say("空闲事务持锁：{value}", _LOCK),
    "LOCK_QUEUE_BEHIND_DDL": Say("{value} 个会话排在等锁的 DDL 后面", "与变更负责人确认能否撤下等锁的 DDL，先放行后面的请求"),
    "LOCK_WAIT_LONG": Say("锁等待最长已 {value}", _LOCK),
    "WAIT_LOCK_HEAVY": Say("锁等待占数据库耗时 {value}", _LOCK),
    "WAIT_LWLOCK_HEAVY": Say("轻量锁等待占数据库耗时 {value}", "按等待事件找出争用的语句和对象，比对同期并发量变化"),
    "WAIT_DATAFILE_READ": Say("读盘等待占数据库耗时 {value}", "找出物理读最多的语句，核对索引和缓存命中率"),
    "ACTIVE_HIGH": Say("活跃会话 {value} 个", "按应用和等待事件拆分活跃会话，先处理占比最高的一类"),
    "SLOWSQL_TOP": Say("最慢 SQL {value}", "核对最慢语句的执行计划和统计信息更新时间"),
    "SLOWSQL_RUNNING": Say("{metric} 已 {value}", "与应用确认执行中的长语句能否中断，再核对执行计划"),
    "MEM_DYNAMIC_HIGH": Say("动态内存使用率 {value}", _MEMORY),
    "MEM_SESSION_HOG": Say("单会话内存峰值 {value}", _MEMORY),
    "MEM_SESSION_OPERATOR": Say("单会话算子内存 {value}", _MEMORY),
    "MEM_CONTEXT_DOMINANT": Say("内存集中在 {obj}，占 {value}", _MEMORY),
    "MEM_CONFIG_OVERCOMMIT": Say("内存参数按最大连接数算已超配：{value}", "核对 work_mem 与最大连接数，按实际并发评估后再调整"),
    "STORAGE_LARGE": Say("{metric} 占用 {value}", "核对数据盘使用率和增长速度，按大表和大索引安排归档或扩容"),
    "WDR_TEMP_SPILL": Say("语句 {obj} 临时文件溢出 {value}", "核对语句 {obj} 的执行计划和 work_mem 变更，评估并发内存后再调整参数"),
    "CFG_NO_TIMEOUT": Say("{metric}", "与应用确认最长可接受时长后，按配置基线设置超时参数"),
    "CACHE_LOW": Say("缓存命中率 {value}", "找出物理读最多的语句，核对是否全表扫描"),
    "VACUUM_XMIN_BLOCKED": Say("有 {value} 个事务或复制槽挡住死元组回收", "找出最早的事务和复制槽，确认业务影响后再处理"),
}
# 长期不变的容量、配置类发现:同级时让位给正在影响业务的
BACKGROUND = frozenset({"STORAGE_LARGE", "CFG_NO_TIMEOUT", "CACHE_LOW", "WAIT_LWLOCK_HEAVY", "WDR_WAIT_CLASS_SKEW",
                        "MEM_CONFIG_OVERCOMMIT"})
SYNC = "SYNC_COMMIT_NO_STANDBY"
_COMMITTING = re.compile(r"\((\d+)/\d+\) 在[:：]\s*COMMIT\b", re.I)
_SECONDS = re.compile(r"^(\d+(?:\.\d+)?)s$")
_BINARY = re.compile(r"^(\d+(?:\.\d+)?)([KMGT])iB$")
_TOP_SQL = re.compile(r"^Top1 avg (\d+(?:\.\d+)?)ms ×(\d+)$")
_SLOWER = re.compile(r"时段内单次平均 ([\d.]+) ms.{0,60}?的 ([\d.]+) 倍")
_HELD = re.compile(r"事务已持续 (\d+(?:\.\d+)?)s")
_APP = re.compile(r"会话 pid=\d+（([A-Za-z][\w.-]{0,62})，")


def _value(item: Any) -> str:
    raw = str(getattr(item, "value", "") or "")
    seconds, slow, size = _SECONDS.match(raw), _TOP_SQL.match(raw), _BINARY.match(raw)
    if slow:
        return "平均 %.1f 秒、执行 %s 次" % (float(slow.group(1)) / 1000, slow.group(2))
    if size:
        return show(float(size.group(1)) * 1024 ** (" KMGT".index(size.group(2))), "字节")
    return "%s 秒" % seconds.group(1) if seconds else tidy(raw)


def _object(item: Any) -> str:
    return next((tidy(o) for o in getattr(item, "objects", ()) or () if tidy(o) and o != WHOLE), "")


def _sync(item: Any, items: Sequence[Any]) -> Say:
    """同步备缺失:只有实测到写事务在等同步,才说写入受阻。"""
    obj = _object(item)
    if not worsening.writes_blocked(items):
        return Say("要求同步提交但没有可用的同步备" + (" " + obj if obj else ""), SYNC_ACTION)
    waiting = next((m.group(1) for it in items for m in [_COMMITTING.search(str(it.value or ""))] if m), "")
    return Say("同步备%s不可用，写入提交受阻%s" % (" %s " % obj if obj else "", "（%s 个活跃会话停在 COMMIT）" % waiting if waiting else ""),
               SYNC_ACTION)


def finding(item: Any, items: Sequence[Any]) -> Say:
    """一条体检实测的写法;概况这类没有单一读数的条目返回空。"""
    from ..evidence import dim_names
    from .fallback_text import INTERNAL_DIMENSION
    code = worsening.code_of(item)
    if code == SYNC:
        return _sync(item, items)
    fields = {"obj": _object(item), "metric": tidy(getattr(item, "metric", "")), "value": _value(item)}
    known = CODES.get(code)
    if known is not None and not (fields["obj"] == "" and "{obj}" in known.fact):
        return Say(tidy(known.fact.format(**fields)), tidy(known.action.format(**fields)))
    if not code or not fields["metric"] or not fields["value"]:
        return Say("")
    name = fields["metric"] if fields["obj"] in fields["metric"] else join(fields["obj"], fields["metric"])
    text = tidy(dim_names.plain(join(name, fields["value"])))
    return Say("" if INTERNAL_DIMENSION.search(text) else text)


def _lock_chain(item: Any) -> Say:
    objects = [str(o) for o in item.objects or ()]
    if not objects:
        return Say("")
    app = objects[1] if len(objects) > 1 and "." not in objects[1] else ""
    text = str(item.summary or "")
    held = _HELD.search(text)
    how = "空闲事务持锁" if "idle in transaction" in text else "持锁"
    return Say("%s会话 %s %s%s，阻塞 %d 个会话" % (app + " " if app else "", objects[0], how,
                                           " %.0f 秒" % float(held.group(1)) if held else "", int(item.value)),
               "与 %s负责人确认会话 %s 的业务结果，再提交或回滚其事务" % (app + " " if app else "应用", objects[0]))


def _running_mem(item: Any) -> Say:
    objects = [str(o) for o in item.objects or ()]
    if not objects:
        return Say("")
    app = _APP.search(str(item.summary or ""))
    sql = objects[1] if len(objects) > 1 and objects[1].isdigit() else ""
    return Say("%s会话 %s 的%s占用内存 %.1f GB" % (app.group(1) + " " if app else "", objects[0],
                                             "语句 %s " % sql if sql else "语句", float(item.value) / 1024),
               "与 %s负责人确认语句%s能否取消，确认前不要直接结束会话" % (app.group(1) + " " if app else "应用",
                                                        " %s " % sql if sql else ""))


def _plan_shift(item: Any) -> Say:
    """换了执行计划的语句:单次耗时与倍数在摘要里(实测按小时的执行历史)。"""
    sql = next((str(o) for o in item.objects or () if str(o).isdigit()), "")
    hit = _SLOWER.search(str(item.summary or ""))
    if not sql or not hit:
        return Say("")
    ms = float(hit.group(1))
    took = "%d 秒" % round(ms / 1000) if ms >= 10000 else "%.1f 秒" % (ms / 1000) if ms >= 1000 else "%d 毫秒" % round(ms)
    return Say("语句 %s 单次耗时 %s，是此前的 %s 倍" % (sql, took, hit.group(2)))


def briefer(fact: str) -> str:
    """放不下时的读数短写法:耗时只写倍数。"""
    return re.sub(r"单次耗时 [^，]+，是此前的 ([\d.]+) 倍", r"单次耗时增至 \1 倍", fact)


# 数值以外、按摘要取读数的来源(值是一组字段)
_BY_SUMMARY = (("sql:sqltune.exec_history", "change"),)
ROOTS: Mapping[Tuple[str, str], Any] = {
    ("triage.lock_chain", "root_waiters"): _lock_chain,
    ("triage.running_mem", "running_sql_mem"): _running_mem,
    ("triage.running_mem", "dynamic_memory_pct"): lambda it: Say("动态内存使用率 %s%%" % it.value),
    ("triage.time_model", "realtime_lock_wait_ratio_pct"): lambda it: Say("%s%% 的活跃会话在等锁" % it.value),
    ("triage.window_sql", "window_sql_plan_shift"): _plan_shift,
    _BY_SUMMARY[0]: _plan_shift,
}
_PLANS = ("triage.window_sql", _BY_SUMMARY[0][0])
# 体检发现 → 同一件事更具体的实测来源
_SHARPER: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("SLOWSQL_", _PLANS), ("LOCK_", ("triage.lock_chain",)), ("WAIT_LOCK", ("triage.lock_chain",)), ("MEM_", ("triage.running_mem",)))
_HOUR = re.compile(r"\b(\d{2}):00 那一小时起")
_SAME = ({"triage.lock_chain", "triage.time_model"},)       # 说的是同一件事的来源:只写最具体的一条
# 标题说的就是这件事时,读数本身已经把对象、现象、影响说全,不再重复标题
TOPICS: Mapping[str, str] = {"triage.lock_chain": "锁|阻塞|空闲事务", "triage.running_mem": "内存"}


# 根因没有可用处置时按标题主题给的第一步
_PLAN = "核对所读表的统计信息更新时间和当前执行计划，经审批后安排收集统计信息"
STEPS: Tuple[Tuple[str, str], ...] = (
    ("同步备|同步确认", SYNC_ACTION),
    ("备份", "核对备份窗口和进度，与运维确认能否避开业务高峰或限速"),
    ("work_mem|溢出|落盘", "核对参数变更记录和溢出量，评估并发内存后决定是否回退参数"),
    ("执行计划|统计信息|Nested Loop", _PLAN),
    ("锁|阻塞|空闲事务", _LOCK),
    ("内存", _MEMORY),
)


def step_for(title: str, items: Iterable[Any] = ()) -> str:
    """按问题的主题给的做法;换执行计划的,所引实测里有表名就写到表。"""
    step = next((step for pattern, step in STEPS if re.search(pattern, title, re.I)), "")
    if step != _PLAN:
        return step
    rows = list(items)
    stale = [str(it.objects[0]) for it in rows if it.metric == "window_sql_table_stats_stale" and it.objects]
    if stale:
        return "经审批后对 %s 收集统计信息，再核对执行计划和单次耗时是否恢复" % "、".join(dict.fromkeys(stale[:2]))
    read = [str(o) for it in rows if (it.source, it.metric) in ROOTS and _plan_shift(it).fact for o in it.objects
            if not str(o).isdigit()]
    return step.replace("所读表", " %s " % "、".join(dict.fromkeys(read[:2]))) if read else step


def covers(title: str, items: Iterable[Any]) -> bool:
    """根因标题说的事,所引实测的读数已经写全了。"""
    return any(re.search(TOPICS[it.source], title) for it in items if it.source in TOPICS)


def hourly(title: str, items: Iterable[Any]) -> str:
    """执行历史按小时统计,「09:00 那一小时起」实际是 9 点多;标题写成 09:00 整的,按统计的精度写。"""
    for item in items:
        for hour in _HOUR.findall(str(item.summary or "")):
            title = re.sub(r"(?<![\d:–~-])%s:00(?![\d:–~-]) ?" % hour, "%d 点多" % int(hour), title)
    return title


def sharper(code: str, cited: Sequence[Any]) -> Say:
    """体检发现所引实测里更具体的那一条:慢 SQL 是哪条语句换了计划,锁是谁持有,内存是哪个会话占着。没有返回空。"""
    sources = next((names for prefix, names in _SHARPER if code.startswith(prefix)), ())
    rows = [it for it in cited if it.source in sources and it.objects]
    says = root_readings(rows)
    return Say(says[0].fact, says[0].action or step_for("执行计划", rows)) if says else Say("")


def _setting(text: str, unit: str) -> str:
    """参数取值的写法:库内记录是「65536、单位 kB」,换成「64 MB」;本来就带单位的照原样写。"""
    from ..evidence import paramchange
    kind, amount = paramchange.value_of(text, unit) or ("", 0)
    if unit and kind == "空间":
        return show(float(amount), "字节")
    return "%s %s" % (text, unit) if unit and kind in ("时间", "数") else text


def _changes(known: str, cited: Sequence[Any], items: Sequence[Any]) -> List[Any]:
    """问题所引的参数变更;没有引用时,取台账里做法(known)提到的那个参数的变更 —— 要早于这条问题的读数。"""
    from ..evidence import paramchange
    rows = [c for c in paramchange.param_changes(cited) if c.complete]
    if rows:
        return rows
    read = [t for t in (paramchange.parse_time(getattr(it, "ts", "")) for it in cited) if t]
    return [c for c in paramchange.param_changes(items) if c.complete and c.param in known and c.timed and read and c.begin < min(read)]


def param_change(code: str, cited: Sequence[Any], items: Sequence[Any] = ()) -> Tuple[List[str], str]:
    """与问题有关的参数变更(见 _changes):(「参数 X 由 A 改为 B」由长到短, 做法)。只写记录里的事实,不写因果。
    几个参数都改过时取这条发现的做法里提到的那个;同一参数前后改过几次、分不清现在是多少的不写;
    长期不变的容量、配置类发现不写。"""
    from ..evidence import paramchange
    if not code or code in BACKGROUND:
        return [], ""
    known = CODES.get(code, Say("")).action
    rows = _changes(known, cited, items)
    names = list(dict.fromkeys(c.param for c in rows))
    if not names:
        return [], ""
    name = next((n for n in names if n in known), names[0])
    same = sorted((c for c in rows if c.param == name), key=lambda c: c.kind != paramchange.PLATFORM_KIND)
    if len({(paramchange.value_of(c.old, c.unit), paramchange.value_of(c.new, c.unit)) for c in same}) > 1:
        return [], ""
    change = same[0]
    old, new = tidy(_setting(change.old, change.unit)), tidy(_setting(change.new, change.unit))
    text = "参数 %s 由 %s 改为 %s%s" % (name, old, new, "（同期共改 %d 项参数）" % len(names) if len(names) > 1 else "")
    seen = next((it.value.get("fetched_at") for it in (*cited, *items) if it.id == change.evidence_id and isinstance(it.value, Mapping)), "")
    at = ""
    if change.timed and change.begin == change.end:
        at = change.begin.strftime("%H:%M " if str(seen)[:10] == change.begin.strftime("%Y-%m-%d") else "%m-%d %H:%M ")
    return list(dict.fromkeys((at + text, text))), "与变更负责人确认 %s 的改动是否符合预期，评估影响后经审批决定是否改回 %s" % (name, old)


def specific(code: str, cited: Sequence[Any], items: Sequence[Any] = ()) -> bool:
    """体检问题已经查到相关变更,或查到是哪条语句、哪个会话。"""
    return bool(param_change(code, cited, items)[0] or sharper(code, cited).fact)


def root_readings(items: Iterable[Any]) -> List[Say]:
    """根因所引实测里能写成「对象 + 读数」的,最多两条,最具体的在前。"""
    found: Dict[Tuple[str, str], Say] = {}
    for item in items:
        key = (str(item.source), str(item.metric))
        plain = isinstance(item.value, (int, float)) and not isinstance(item.value, bool)
        if key in ROOTS and key not in found and (plain or key in _BY_SUMMARY):
            say = ROOTS[key](item)
            if say.fact:
                found[key] = say
    ordered = [k for k in ROOTS if k in found]
    kept: List[Tuple[str, str]] = []
    for key in ordered:
        if not any(key[0] in group and any(k[0] in group and k[0] != key[0] for k in kept) for group in _SAME):
            kept.append(key)
    return [found[k] for k in kept[:2]]
