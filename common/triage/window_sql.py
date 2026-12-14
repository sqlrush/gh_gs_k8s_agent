"""所问时段凑不出对比快照对时:找时段内活跃会话涨得最多的语句,核对它的单次耗时与执行计划(v1.7.0)。

**为什么要有。** 已恢复的冲高(告警时段十几二十分钟)常落在两次整点 WDR 快照之间,凑不出对比快照对,首诊就没有语句
增量;那条语句又是「单次变慢」(按既有口径不成候选,只作定向查证的线索),首诊只能停在「时段实测确证不到具体对象」,
调度计划里也没有查语句的分支。计划突变一类的冲高因此怎么也落不到语句上。

**怎么查(不加白名单脚本,取数都有上限)。** 只在有所问时段、又没有语句增量(没有对比快照对)时做:
  1. 时段与之前同长一段各取一次 diag.asp_sql_series(落表 gs_asp 按分钟、按语句;前 TOP_SQL 条语句,ROW_LIMIT 行,
     与巡检拐点定位同一口径),平均活跃会话涨得最多的那条是线索;
  2. 只拿这一条查 sqltune.exec_history(近 HISTORY_DAYS 天按小时的执行次数、单次平均与计划指纹,计划只在变化时给):
     时段里的单次平均到了此前各小时中位数的 RATIO 倍(与语句增量判「单次变慢」同一倍数)、且计划指纹变了,两样都成立
     才算数;少一样就到此为止,不记、也不往下取;
  3. 新计划里读到的表(只认标识符,最多 MAX_TABLES 张)各取一次统计新鲜度(sqltune.stats_freshness)与目录行数
     (sqltune.tables):最近一次收集统计的时刻(早于还是晚于换计划)、统计行数与实时行数。只写实测,不下「统计过期」的结论。
记成时段实测(winprobe.Fact),语句那条作 B_SQL 定向查证的线索(assessment 排到语句线索最前),首诊不再停在
「确证不到具体对象」;判断模板按潜在根因预填这条语句(potential.py)。候选仍由取计划那一步按既有规则给,这里不新增候选。
"""
from __future__ import annotations

import datetime as _dt
import re
import statistics
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import statsrows
from ..grmp.safe_call import format_unavailable, safe_run
from .runtime_plan import scanned_tables
from .winprobe import Fact

SERIES_SCRIPT = "diag.asp_sql_series"
HISTORY_SCRIPT = "sqltune.exec_history"
FRESH_SCRIPT = "sqltune.stats_freshness"
TABLES_SCRIPT = "sqltune.tables"
SOURCE = "triage.window_sql"
METRIC = "window_sql_plan_shift"
STATS_METRIC = "window_sql_table_stats"
# 所读表最近一次收集统计早于换计划、统计行数又少于实时行数(都是实测):潜在根因据此挂「收集统计信息」处置(potential.py)
STATS_STALE_METRIC = "window_sql_table_stats_stale"
# 巡检拐点定位(onset.py)记同一类实测时用 facts.Fact 的来源写法;认台账条目时两种都认
HISTORY_SOURCE = "sql:" + HISTORY_SCRIPT
FRESH_SOURCE = "sql:" + FRESH_SCRIPT
# 拐点定位核对到换计划时,按语句号再取一次语句统计视图里的执行用户(已登记的脚本);潜在根因引它、标题写出用户
USER_SCRIPT = "sqlfetch.from_statement"
USER_SOURCE = "sql:" + USER_SCRIPT
TOP_SQL = 10                 # 与巡检拐点定位(onset_series.TOP_SQL / ROW_LIMIT)同一口径,单测核对
ROW_LIMIT = 2000
HISTORY_DAYS = 7             # 与 gaussdb-sqltune 取执行历史同一天数
RATIO = 2.0                  # 单次变慢的倍数:与 sql_delta 判 per_call_slower 同一值,单测核对
MAX_TABLES = 3
MIN_LEFT_S = 1.0
# 两次序列随首诊第一批并发取;线索成立后的执行历史与两次表统计(最多 3 次)另给这么多秒,不占首诊前面的时限
FOLLOW_S = 6.0
TASK_DURING, TASK_BEFORE = "triage.window_sql_during", "triage.window_sql_before"
SKIP_NOTE = "%s:首诊时限不够,没核对时段里活跃会话涨得最多的那条语句的执行历史" % HISTORY_SCRIPT
_TS = "%Y-%m-%d %H:%M:%S"
_IDENT = re.compile(r"[a-z_][a-z0-9_$]*", re.I | re.ASCII)
_HEAD = re.compile(r"^\s*(?:->\s*)?([A-Z][A-Za-z ]*?)\s*(?:\(|\bon\b|\busing\b|$)")
# 带实际行数的计划里扫描节点的「估算行数 / 实际行数」(每次循环):Scan … on 表 (cost=… rows=估算 …) (actual … rows=实际 …)
_SCAN_ROWS = re.compile(r"\bScan\b(?:\s+Backward)?(?:\s+using\s+\S+)?\s+on\s+([A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)?)"
                        r"[^\n(]*\(cost=[^)]*?\brows=(\d+)[^)]*\)\s*\(actual[^)]*?\brows=(\d+)")
# 写成「行数估算偏差」:证据门认「估算…偏差」这类说法,作收集统计信息的依据(grounding._action_mechanism_error)
MISEST_CLAUSE = "；新计划里 %s 的行数估算偏差：估算 %d 行、实际 %d 行"
# 同一份执行历史里的逐日次数:此前连续几天每天同一小时都执行时才写(「明天同一时间还会跑」的依据);时段内次数落在
# 此前逐日次数的范围内(上下放宽 DAILY_SLACK)才写「执行次数没变」
DAILY_CLAUSE = "；%s此前 %d 天每天 %s 那一小时都执行、每天 %s 次，时段内 %d 次"
DAILY_UNCHANGED = "执行次数没变："
DAILY_MIN_DAYS = 2
DAILY_SLACK = 0.1
_DAILY = re.compile(r"；(执行次数没变：)?此前 (\d+) 天每天 (\S+?) 那一小时都执行、每天 (\S+?) 次，时段内 (\d+) 次")
_MISEST = re.compile(r"新计划里 ([A-Za-z_][\w$.]*) 的行数估算偏差：估算 (\d+) 行、实际 (\d+) 行")


@dataclass(frozen=True)
class Leader:
    sql_id: str
    before: float
    during: float
    text: str


@dataclass(frozen=True)
class Daily:
    """此前连续 days 天每天 hours 那几小时都执行;记下的执行次数每天 low–high 次,时段内 during 次。"""
    days: int
    hours: Tuple[str, ...]
    low: int
    high: int
    during: int

    @property
    def unchanged(self) -> bool:
        return self.low * (1 - DAILY_SLACK) <= self.during <= self.high * (1 + DAILY_SLACK)

    @property
    def hours_label(self) -> str:
        return "、".join(h + ":00" for h in self.hours)

    @property
    def runs_label(self) -> str:
        return str(self.low) if self.low == self.high else "%d–%d" % (self.low, self.high)


@dataclass(frozen=True)
class Shift:
    changed_at: str
    before_sig: str
    during_sig: str
    before_ms: float
    during_ms: float
    days: int
    before_head: str
    during_head: str
    tables: Tuple[str, ...]
    misestimate: Optional[Tuple[str, int, int]] = None    # 新计划里估算偏差最大的扫描:(表, 估算行数, 实际行数)
    daily: Optional[Daily] = None                          # 同一份执行历史里的逐日次数

    @property
    def ratio(self) -> float:
        return self.during_ms / self.before_ms


def _num(value: Any) -> Optional[float]:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- 线索语句

def _averages(rows: Sequence[Mapping[str, Any]]) -> Tuple[Dict[str, float], Dict[str, str]]:
    """语句号 → 这一段的平均活跃会话(样本数 / 采样点数,没出现的分钟按 0 算);语句号 → 语句摘要。"""
    points = {str(r.get("minute_ts")): _num(r.get("sample_points")) or 0.0 for r in rows}
    total = sum(points.values())
    if total <= 0:
        return {}, {}
    samples: Dict[str, float] = {}
    texts: Dict[str, str] = {}
    for r in rows:
        sid = str(r.get("sql_id") or "").strip()
        if sid in ("", "0"):
            continue
        samples = {**samples, sid: samples.get(sid, 0.0) + (_num(r.get("sample_rows")) or 0.0)}
        texts = texts if sid in texts else {**texts, sid: str(r.get("query_sample") or "").strip()}
    return {sid: n / total for sid, n in samples.items()}, texts


def leader(during_rows: Sequence[Mapping[str, Any]], before_rows: Sequence[Mapping[str, Any]]) -> Optional[Leader]:
    """时段内平均活跃会话比之前同长一段涨得最多的语句;没有上涨的返回 None。"""
    during, texts = _averages(during_rows)
    before, _ = _averages(before_rows)
    grown = [(sid, before.get(sid, 0.0), avg) for sid, avg in during.items() if avg > before.get(sid, 0.0)]
    if not grown:
        return None
    sid, pre, post = max(grown, key=lambda g: (g[2] - g[1], g[0]))
    return Leader(sid, round(pre, 2), round(post, 2), texts.get(sid, ""))


# ---------------------------------------------------------------- 单次耗时与计划

def _head(plan: str) -> str:
    """计划里第一个算子名(跳过 Datanode Name 这类抬头行)。"""
    for line in str(plan or "").splitlines():
        m = _HEAD.match(line)
        if m and ":" not in line.split("(")[0]:
            return m.group(1).strip()
    return ""


def _dominant(rows: Sequence[Mapping[str, Any]]) -> str:
    runs: Dict[str, float] = {}
    for r in rows:
        sig = str(r.get("plan_sig") or "").strip()
        if sig:
            runs = {**runs, sig: runs.get(sig, 0.0) + (_num(r.get("runs")) or 0.0)}
    return max(runs, key=lambda s: (runs[s], s)) if runs else ""


def _plan_of(rows: Sequence[Mapping[str, Any]], sig: str) -> str:
    return next((str(r.get("query_plan") or "") for r in rows
                 if str(r.get("plan_sig") or "") == sig and str(r.get("query_plan") or "").strip()), "")


def misestimate(plan: str) -> Optional[Tuple[str, int, int]]:
    """计划里少估最严重的扫描:实际行数过了 statsrows.ROWS_MIN、估算不到实际的 statsrows.ROWS_RATIO(与统计少估同一口径);
    没有实际行数(只是估算计划)或都没少估时 None。"""
    hits = [(m.group(1), int(m.group(2)), int(m.group(3))) for m in _SCAN_ROWS.finditer(str(plan or ""))]
    bad = [h for h in hits if h[2] >= statsrows.ROWS_MIN and h[1] < h[2] * statsrows.ROWS_RATIO]
    return max(bad, key=lambda h: (h[2] / max(h[1], 1), h[0])) if bad else None


def misestimate_of(item: Any) -> Optional[Tuple[str, int, int]]:
    """换计划实测摘要里写的估算偏差(MISEST_CLAUSE);没有时 None。"""
    m = _MISEST.search(str(getattr(item, "summary", "") or ""))
    return (m.group(1), int(m.group(2)), int(m.group(3))) if m else None


def _runs(row: Mapping[str, Any]) -> float:
    return _num(row.get("runs")) or 0.0


def _consecutive(days: Sequence[str]) -> bool:
    try:
        dates = [_dt.datetime.strptime(d, "%Y-%m-%d") for d in days]
    except ValueError:
        return False
    return all((b - a).days == 1 for a, b in zip(dates, dates[1:]))


def _daily(before: Sequence[Mapping[str, Any]], during: Sequence[Mapping[str, Any]]) -> Optional[Daily]:
    """时段里执行的那几个钟点,此前连续 DAILY_MIN_DAYS 天以上每天都在这几个钟点执行时给出逐日次数;否则 None。"""
    ran = [r for r in during if _runs(r) > 0]
    hours = tuple(sorted({str(r.get("hour") or "")[11:13] for r in ran}))
    if not hours:
        return None
    per_day: Dict[str, float] = {}
    for r in before:
        if str(r.get("hour") or "")[11:13] in hours:
            day = str(r.get("hour"))[:10]
            per_day = {**per_day, day: per_day.get(day, 0.0) + _runs(r)}
    days = sorted(d for d, n in per_day.items() if n > 0)
    if len(days) < DAILY_MIN_DAYS or not _consecutive([*days, str(ran[0].get("hour"))[:10]]):
        return None
    counts = [int(per_day[d]) for d in days]
    return Daily(len(days), hours, min(counts), max(counts), int(sum(_runs(r) for r in ran)))


def daily_of(item: Any) -> Optional[Tuple[bool, int, str, str, int]]:
    """换计划实测摘要里写的逐日次数:(执行次数没变, 天数, 钟点, 每天次数, 时段内次数);没有时 None。"""
    m = _DAILY.search(str(getattr(item, "summary", "") or ""))
    return (bool(m.group(1)), int(m.group(2)), m.group(3), m.group(4), int(m.group(5))) if m else None


def plan_shift(rows: Sequence[Mapping[str, Any]], begin: str, end: str) -> Optional[Shift]:
    """exec_history 的行 → 时段里换了计划且单次变慢时的 Shift;少一样返回 None。"""
    start_hour, stop = str(begin)[:13] + ":00", str(end)[:16]
    ordered = sorted(rows, key=lambda r: str(r.get("hour") or ""))
    before = [r for r in ordered if str(r.get("hour") or "") < start_hour]
    during = [r for r in ordered if start_hour <= str(r.get("hour") or "") <= stop]
    old_sig, new_sig = _dominant(before), _dominant(during)
    old_ms = [v for v in (_num(r.get("avg_ms")) for r in before) if v is not None and v > 0]
    runs = sum(_num(r.get("runs")) or 0.0 for r in during)
    if not (old_sig and new_sig and old_sig != new_sig and old_ms and runs > 0):
        return None
    new_ms = sum((_num(r.get("avg_ms")) or 0.0) * (_num(r.get("runs")) or 0.0) for r in during) / runs
    base = statistics.median(old_ms)
    if new_ms < RATIO * base:
        return None
    changed = next(str(r.get("hour")) for r in during if str(r.get("plan_sig") or "") == new_sig)
    plan = _plan_of(ordered, new_sig)
    tables = tuple(t.rsplit(".", 1)[-1] for t in scanned_tables(plan) or scanned_tables(_plan_of(ordered, old_sig)))
    return Shift(changed, old_sig, new_sig, round(base, 2), round(new_ms, 2),
                 len({str(r.get("hour"))[:10] for r in before}), _head(_plan_of(ordered, old_sig)), _head(plan),
                 tuple(dict.fromkeys(t for t in tables if _IDENT.fullmatch(t)))[:MAX_TABLES], misestimate(plan),
                 _daily(before, during))


# ---------------------------------------------------------------- 实测的写法

def _hm(text: str) -> str:
    return str(text)[11:16]


def _shift_fact(lead: Leader, shift: Shift, begin: str, end: str, objects: Tuple[str, ...]) -> Fact:
    heads = "，首个算子 %s → %s" % (shift.before_head, shift.during_head) if shift.before_head and shift.during_head else ""
    text = "（%s）" % lead.text if lead.text else ""
    summary = ("所问时段 %s–%s 里活跃会话涨得最多的语句 %s%s：平均活跃会话 %.1f → %.1f 个；按小时的执行历史"
               "（statement_history）：%s 那一小时起执行计划变了（计划指纹 %s → %s%s），时段内单次平均 %.1f ms，"
               "是此前 %d 天同一语句单次平均约 %.1f ms 的 %.1f 倍") % (
        _hm(begin), _hm(end), lead.sql_id, text, lead.before, lead.during, shift.changed_at, shift.before_sig[:8],
        shift.during_sig[:8], heads, shift.during_ms, shift.days, shift.before_ms, shift.ratio)
    summary += MISEST_CLAUSE % shift.misestimate if shift.misestimate else ""
    daily = shift.daily
    summary += DAILY_CLAUSE % (DAILY_UNCHANGED if daily.unchanged else "", daily.days, daily.hours_label,
                               daily.runs_label, daily.during) if daily else ""
    return Fact(SOURCE, summary, METRIC, shift.during_ms, shift.before_ms, objects, category="sql")


def _collected(row: Mapping[str, Any]) -> Tuple[str, str]:
    """(最近一次收集统计的时刻, 手动 / 自动);从没收集过时 ("", "")。"""
    seen = [(str(row.get(k) or ""), how) for k, how in (("last_analyze", "手动收集"), ("last_autoanalyze", "自动收集"))
            if re.match(r"\d{4}-\d\d-\d\d", str(row.get(k) or ""))]
    return max(seen) if seen else ("", "")


def _stats_fact(sid: str, shift: Shift, fresh: Mapping[str, Any], tuples: Optional[float]) -> Fact:
    name = "%s.%s" % (fresh.get("schemaname") or "", fresh.get("relname") or "")
    at, how = _collected(fresh)
    when = ("最近一次收集统计 %s（%s），%s它换计划的 %s 那一小时" % (
        at, how, "早于" if at[:13] < shift.changed_at[:13] else "晚于", shift.changed_at)) if at else "从没收集过统计"
    live = _num(fresh.get("n_live_tup"))
    parts = [label % value for label, value in (("统计行数（reltuples）%d", tuples), ("实时行数（n_live_tup）%d", live))
             if value is not None]
    rows = "；" + "，".join(parts) if parts else ""
    stale = bool(at) and at[:13] < shift.changed_at[:13] and tuples is not None and live is not None and tuples < live
    return Fact(SOURCE, "语句 %s 读的表 %s：%s%s" % (sid, name, when, rows), STATS_STALE_METRIC if stale else STATS_METRIC,
                live, tuples, (name,), category="sql")


def _table_facts(runner: Any, sid: str, shift: Shift) -> Tuple[Tuple[Fact, ...], List[str]]:
    if not shift.tables:
        return (), []
    names = ",".join("'%s'" % t for t in shift.tables)
    fresh = safe_run(runner, FRESH_SCRIPT, {"names": names})
    cat = safe_run(runner, TABLES_SCRIPT, {"names": names})
    notes = format_unavailable([fresh, cat])
    tuples = {(str(r.get("nspname") or ""), str(r.get("relname") or "")): _num(r.get("reltuples"))
              for r in (cat.rows if cat.ok else ())}
    rows = fresh.rows if fresh.ok else ()
    order = {t: i for i, t in enumerate(shift.tables)}
    rows = sorted((r for r in rows if str(r.get("relname") or "") in order), key=lambda r: order[str(r.get("relname"))])
    return tuple(_stats_fact(sid, shift, r, tuples.get((str(r.get("schemaname") or ""), str(r.get("relname") or ""))))
                 for r in rows), notes


def _qualified(shift: Shift, facts: Sequence[Fact]) -> Tuple[str, ...]:
    named = {f.objects[0].rsplit(".", 1)[-1]: f.objects[0] for f in facts if f.objects}
    return tuple(named.get(t, t) for t in shift.tables)


# ---------------------------------------------------------------- 取数

def _before_window(begin: str, end: str) -> Optional[Tuple[str, str]]:
    try:
        b, e = (_dt.datetime.strptime(str(v)[:19], _TS) for v in (begin, end))
    except ValueError:
        return None
    return ((b - (e - b)).strftime(_TS), b.strftime(_TS)) if b < e else None


def check_statement(runner: Any, lead: Leader, begin: str, end: str, *, deadline: float = float("inf"),
                    clock: Callable[[], float] = time.monotonic) -> Tuple[Tuple[Fact, ...], List[str]]:
    """已知线索语句时(巡检拐点定位找出的「拐点后涨得最多的语句」也可直接用):核对单次耗时与计划,成立时连同所读表的统计。"""
    if deadline - clock() < MIN_LEFT_S:
        return (), [SKIP_NOTE]
    hist = safe_run(runner, HISTORY_SCRIPT, {"sid": int(lead.sql_id), "days": HISTORY_DAYS})
    if not hist.ok:
        return (), list(format_unavailable([hist]))
    shift = plan_shift(hist.rows, begin, end)
    if shift is None:
        return (), []
    tables, notes = _table_facts(runner, lead.sql_id, shift) if deadline - clock() >= MIN_LEFT_S else ((), [])
    return (_shift_fact(lead, shift, begin, end, (lead.sql_id, *_qualified(shift, tables))), *tables), notes


def tasks(runner: Any, begin: str, end: str) -> Dict[str, Callable[[], Any]]:
    """首诊第一批并发任务:时段与之前同长一段的按语句活跃会话。时段写法不对时不加。"""
    prior = _before_window(begin, end)
    if prior is None:
        return {}
    window = {"top": TOP_SQL, "limit": ROW_LIMIT}
    during = {"begin_time": str(begin)[:19], "end_time": str(end)[:19], **window}
    before = {"begin_time": prior[0], "end_time": prior[1], **window}
    return {TASK_DURING: lambda: safe_run(runner, SERIES_SCRIPT, during),
            TASK_BEFORE: lambda: safe_run(runner, SERIES_SCRIPT, before)}


def follow(runner: Any, raw: Mapping[str, Any], begin: str, end: str, *, deadline: float,
           clock: Callable[[], float] = time.monotonic) -> Tuple[Tuple[Fact, ...], List[str]]:
    """拿第一批取到的两段序列找线索语句,再核对它(取数见模块说明)。没取这两段、没有线索或不成立时返回空。"""
    cur, old = raw.get(TASK_DURING), raw.get(TASK_BEFORE)
    if cur is None or old is None:
        return (), []
    if not (cur.ok and old.ok):
        return (), list(format_unavailable([cur, old]))
    lead = leader(cur.rows, old.rows)
    if lead is None or not re.fullmatch(r"-?\d+", lead.sql_id):
        return (), []
    return check_statement(runner, lead, begin, end, deadline=deadline, clock=clock)


def observe(runner: Any, begin: str, end: str, *, deadline: float,
            clock: Callable[[], float] = time.monotonic) -> Tuple[Tuple[Fact, ...], List[str]]:
    """不经首诊并发、直接取两段序列再核对(单独调用时用)。时段写法不对、时间不够时返回空。"""
    if deadline - clock() < MIN_LEFT_S:
        return (), []
    raw = {key: task() for key, task in tasks(runner, begin, end).items()}
    return follow(runner, raw, begin, end, deadline=deadline, clock=clock)


# ---------------------------------------------------------------- 台账里认这类实测(首诊记的与拐点定位记的两种)

def _value(item: Any) -> Mapping[str, Any]:
    value = getattr(item, "value", None)
    return value if isinstance(value, Mapping) else {}


def _measured(item: Any) -> bool:
    return getattr(item, "kind", "measured") == "measured" and getattr(item, "confirmed", True)


def is_shift(item: Any) -> bool:
    """换了计划又单次变慢的那条实测(首诊 metric=METRIC;拐点定位 source=HISTORY_SOURCE、值里带语句号)。"""
    return _measured(item) and bool(getattr(item, "objects", ())) and (
        getattr(item, "metric", "") == METRIC
        or (getattr(item, "source", "") == HISTORY_SOURCE and bool(_value(item).get("sql_id"))))


def is_stats(item: Any) -> bool:
    return _measured(item) and bool(getattr(item, "objects", ())) and (
        getattr(item, "metric", "") in (STATS_METRIC, STATS_STALE_METRIC) or getattr(item, "source", "") == FRESH_SOURCE)


def is_stale(item: Any) -> bool:
    """所读表最近一次收集统计早于换计划、统计行数少于实时行数。"""
    return is_stats(item) and (getattr(item, "metric", "") == STATS_STALE_METRIC or bool(_value(item).get("stale")))


def stats_rows(item: Any) -> Tuple[Optional[float], Optional[float]]:
    """(统计行数, 实时行数):首诊的条目是 baseline / value,拐点定位的在值里。"""
    v = _value(item)
    if v:
        return _num(v.get("reltuples")), _num(v.get("live_tuples"))
    return _num(getattr(item, "baseline", None)), _num(getattr(item, "value", None))


def shift_items(items: Sequence[Any]) -> List[Any]:
    """台账里换计划的实测(按台账顺序);提交块据此按潜在根因预填。"""
    return [it for it in items if is_shift(it)]


def is_user_of(item: Any, sql_id: Any) -> bool:
    """拐点定位为语句 sql_id 记的执行用户实测(值里带语句号与用户名)。"""
    v = _value(item)
    return (_measured(item) and getattr(item, "source", "") == USER_SOURCE and bool(v.get("user_name"))
            and str(v.get("sql_id", "")) == str(sql_id))


def user_of(items: Sequence[Any], sql_id: Any) -> Optional[Any]:
    """台账里语句 sql_id 的执行用户实测;没有时 None。"""
    return next((it for it in items if is_user_of(it, sql_id)), None)


def user_name(item: Any) -> str:
    return str(_value(item).get("user_name") or "")


def lead_sql(facts: Sequence[Any]) -> str:
    """时段实测里那条换了计划的语句号(作 B_SQL 线索);没有时空串。"""
    hit = next((f for f in facts if getattr(f, "metric", "") == METRIC and getattr(f, "objects", ())), None)
    return str(hit.objects[0]) if hit is not None else ""
