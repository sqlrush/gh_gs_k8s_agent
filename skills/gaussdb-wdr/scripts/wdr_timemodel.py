"""窗口时间模型:实例级各项耗时,逐项与上一窗口比每秒耗时(2026-12-09,试跑发现)。

collect 本来就取 waitevent.instance_time,原来只用 DB_TIME、CPU_TIME 两项:解析、生成计划的时间暴涨
(硬解析增多)在报告里一个字都没有,只看 WDR 的人发现不了,要另跑等待事件才看得到。现在:

  · Load Profile 表后一行列出 DB time、CPU、执行、解析、计划、改写、数据 IO,括号里是每秒耗时较上一窗口的倍数;
  · 解析 + 生成计划占 DB time 明显上升时出 WDR_PARSE_PLAN_HEAVY(阈值见 thresholds.parse_plan_*);
  · 上一窗口的 DB time 与时长留在 opt.time_model,给 Top SQL 判断「DB time 的上升来自谁」(wdr_culprit.py)。

**上一窗口** = 紧挨在起点之前、快照个数相同的那一段(b-(e-b) → b)。两段墙钟长度可能不同,所以比每秒耗时,
不比总量。上一窗口取不到(快照已清理、窗口内累计计数倒退、时长读不到)时如实写「未比较」及原因,不拿 0 顶。
各项之间有包含关系(CPU、数据 IO 含在执行里,执行、解析、计划又含在 DB time 里),不能相加 —— 表后那一行写明。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import dataclasses
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping, Optional, Tuple

from model import DIM_LOADPROFILE, DimResult, Finding, Severity
from util import summarize_err

from common import access  # 由入口脚本把仓库根放上 sys.path
from common.grmp.values import as_int, is_null

TIME_SCRIPT = "waitevent.instance_time"
WINDOW_SCRIPT = "wdr.window"
# 报告里列的项(内核项名, 显示名),按「总量 → 干活 → 编译三段 → 读盘」排
ITEMS = (("DB_TIME", "DB time"), ("CPU_TIME", "CPU"), ("EXECUTION_TIME", "执行"), ("PARSE_TIME", "解析"),
         ("PLAN_TIME", "计划"), ("REWRITE_TIME", "改写"), ("DATA_IO_TIME", "数据 IO"))
PARSE_PLAN = ("PARSE_TIME", "PLAN_TIME")
CODE = "WDR_PARSE_PLAN_HEAVY"


@dataclass(frozen=True)
class Side:
    """一个窗口的时间模型。seconds 是墙钟长度,0 = 读不到。stats:内核项名 → 增量微秒。"""
    begin: int
    end: int
    seconds: int
    stats: Mapping[str, int]


@dataclass(frozen=True)
class TimeModel:
    cur: Optional[Side]
    prev: Optional[Side] = None
    why: str = ""             # 本窗口取不到的原因
    prev_why: str = ""        # 没和上一窗口比的原因


def prev_pair(b: int, e: int) -> Optional[Tuple[int, int]]:
    """紧挨在起点之前、快照个数相同的那一段;起点之前不够长时没有。"""
    span = e - b
    return (b - span, b) if span > 0 and b - span >= 1 else None


def fetch_stats(runner, b: int, e: int) -> Tuple[Mapping[str, int], str]:
    """(内核项名 → 增量微秒, 取不到的原因)。空值的项跳过(显示「未采到」);任何一项倒退 → 整段不能作差。"""
    try:
        rows = runner.run(TIME_SCRIPT, {"b": b, "e": e})
    except access.QueryError as exc:
        return {}, summarize_err(exc)
    stats = {}
    for r in rows or []:
        name, raw = str(r.get("stat_name") or ""), r.get("delta_us")
        if not name or is_null(raw):
            continue
        try:
            value = as_int(raw)
        except ValueError:
            return {}, "%s 的增量不是数字" % name
        if value < 0:
            return {}, "快照 %d→%d 之间累计计数倒退（实例重启或统计重置），这一段不能作差" % (b, e)
        stats[name] = value
    if "DB_TIME" not in stats:
        return {}, "快照 %d→%d 没返回 DB_TIME" % (b, e)
    return MappingProxyType(stats), ""


def window_seconds(runner, b: int, e: int) -> Tuple[int, str]:
    try:
        rows = runner.run(WINDOW_SCRIPT, {"begin": b, "end": e})
    except access.QueryError as exc:
        return 0, summarize_err(exc)
    if not rows:
        return 0, "快照 %d/%d 已不存在" % (b, e)
    try:
        minutes = as_int(rows[0].get("dur"))
    except ValueError:
        return 0, "快照 %d→%d 的时长不是数字" % (b, e)
    return (minutes * 60, "") if minutes > 0 else (0, "快照 %d→%d 的时长读不到" % (b, e))


def collect(runner, opt) -> TimeModel:
    """本窗口与上一窗口的时间模型。只读两条白名单脚本;取数失败写进原因,不抛 QueryError。"""
    b, e = int(opt.begin), int(opt.end)
    stats, why = fetch_stats(runner, b, e)
    if why:
        return TimeModel(None, why=why)
    cur = Side(b, e, int(getattr(opt, "window_s", 0) or 0), stats)
    pair = prev_pair(b, e)
    if pair is None:
        return TimeModel(cur, prev_why="起点之前没有快照个数相同的一段")
    prev_stats, prev_why = fetch_stats(runner, *pair)
    if prev_why:
        return TimeModel(cur, prev_why=prev_why)
    seconds, sec_why = window_seconds(runner, *pair)
    if sec_why:
        return TimeModel(cur, prev_why=sec_why)
    return TimeModel(cur, Side(pair[0], pair[1], seconds, prev_stats))


def compare_reason(tm: TimeModel) -> str:
    """不能逐项比每秒耗时的原因;能比时是空串。"""
    if tm.cur is None:
        return tm.why or "本窗口时间模型取不到"
    if tm.prev is None:
        return tm.prev_why or "上一窗口取不到"
    if tm.cur.seconds <= 0:
        return "本窗口时长读不到"
    return "" if tm.prev.seconds > 0 else "上一窗口时长读不到"


def factor(tm: TimeModel, name: str) -> Optional[float]:
    """每秒耗时 本窗口 ÷ 上一窗口。不能比、或上一窗口这一项为 0 / 没有时是 None。"""
    if compare_reason(tm) or name not in tm.cur.stats or not tm.prev.stats.get(name):
        return None
    return (tm.cur.stats[name] / tm.cur.seconds) / (tm.prev.stats[name] / tm.prev.seconds)


def db_time_rates(tm: Optional[TimeModel]) -> Optional[Tuple[int, int, int, int]]:
    """(本窗口 DB time 微秒, 本窗口秒, 上一窗口 DB time 微秒, 上一窗口秒);任何一项不可用时 None。"""
    if tm is None or compare_reason(tm):
        return None
    cur_db, prev_db = tm.cur.stats.get("DB_TIME", 0), tm.prev.stats.get("DB_TIME", 0)
    if cur_db <= 0 or prev_db <= 0:
        return None
    return cur_db, tm.cur.seconds, prev_db, tm.prev.seconds


def factor_text(value: Optional[float]) -> str:
    if value is None:
        return ""
    return "×%.1f" % value if value < 10 else "×%.0f" % value


def _seconds_text(us: int) -> str:
    s = us / 1e6
    return "%.0fs" % s if s >= 10 else "%.2fs" % s


def _item_text(tm: TimeModel, name: str, label: str, compared: bool) -> str:
    value = tm.cur.stats.get(name)
    if value is None:
        return "%s 未采到" % label
    if not compared:
        return "%s %s" % (label, _seconds_text(value))
    if not tm.prev.stats.get(name):
        return "%s %s（上一窗口为 0）" % (label, _seconds_text(value))
    return "%s %s（%s）" % (label, _seconds_text(value), factor_text(factor(tm, name)))


def footer_line(tm: Optional[TimeModel]) -> str:
    """Load Profile 表后那一行;本窗口取不到时空串(DB time 取不到时整个维度已经降级)。"""
    if tm is None or tm.cur is None:
        return ""
    reason = compare_reason(tm)
    head = ("时间模型（窗口内各项耗时；括号里是每秒耗时与上一窗口 snap %d→%d 之比）：" % (tm.prev.begin, tm.prev.end)
            if not reason else "时间模型（窗口内各项耗时；未与上一窗口比较：%s）：" % reason.rstrip("。"))
    body = "、".join(_item_text(tm, name, label, not reason) for name, label in ITEMS)
    return head + body + "。各项有包含关系，不能相加。"


def _share(side: Optional[Side]) -> Optional[float]:
    if side is None or not side.stats.get("DB_TIME") or not any(n in side.stats for n in PARSE_PLAN):
        return None
    return 100.0 * sum(side.stats.get(n, 0) for n in PARSE_PLAN) / side.stats["DB_TIME"]


def _severity(share: float, prev_share: Optional[float], th) -> Tuple[Optional[Severity], str]:
    """(严重度, 阈值说明);不报时严重度为 None。"""
    rising = prev_share is not None and (prev_share <= 0 or share >= prev_share * th.parse_plan_rise_factor)
    rise = "且较上一窗口 ≥%g 倍" % th.parse_plan_rise_factor
    if rising and share >= th.parse_plan_share_warn:
        return Severity.WARN, "≥%g%% %s" % (th.parse_plan_share_warn, rise)
    if rising and share >= th.parse_plan_share_notice:
        return Severity.NOTICE, "≥%g%% %s" % (th.parse_plan_share_notice, rise)
    if prev_share is None and share >= th.parse_plan_share_warn:
        return Severity.NOTICE, "≥%g%%（没有上一窗口可比）" % th.parse_plan_share_warn
    return None, ""


def parse_plan_finding(tm: Optional[TimeModel], th) -> Optional[Finding]:
    """解析 + 生成计划占 DB time 明显上升 → WDR_PARSE_PLAN_HEAVY;不够线时 None。"""
    share = _share(tm.cur) if tm is not None else None
    if share is None:
        return None
    prev_share = _share(tm.prev) if not compare_reason(tm) else None
    severity, threshold = _severity(share, prev_share, th)
    if severity is None:
        return None
    stats = tm.cur.stats
    then = ("；上一窗口 snap %d→%d 占 %.1f%%，每秒耗时解析 %s、计划 %s" % (
        tm.prev.begin, tm.prev.end, prev_share, factor_text(factor(tm, "PARSE_TIME")) or "（上一窗口为 0）",
        factor_text(factor(tm, "PLAN_TIME")) or "（上一窗口为 0）") if prev_share is not None else "")
    evidence = ("snap_global_instance_time：解析 %s、生成计划 %s，合计占窗口 DB time %.1f%%%s。"
                "解析与生成计划的时间明显上升，多见于硬解析增多（语句没用绑定变量、字面值各不相同，或计划缓存频繁失效）；"
                "对照 Top SQL 里调用多、单次耗时短、窗口内新出现的语句" % (
                    _seconds_text(stats.get("PARSE_TIME", 0)), _seconds_text(stats.get("PLAN_TIME", 0)), share, then))
    return Finding(DIM_LOADPROFILE, CODE, severity, "解析+生成计划占 DB time", "%.1f%%" % share, threshold, evidence)


def _notes(tm: TimeModel) -> dict:
    """进 JSON 的明细:各项秒数、上一窗口秒数与倍数。"""
    reason = compare_reason(tm)
    items = {}
    for name, _label in ITEMS:
        if name not in tm.cur.stats:
            continue
        prev = tm.prev.stats.get(name) if tm.prev is not None else None
        items[name] = {"seconds": round(tm.cur.stats[name] / 1e6, 3),
                       "prev_seconds": round(prev / 1e6, 3) if prev is not None else None,
                       "factor": round(factor(tm, name), 3) if factor(tm, name) is not None else None}
    return {"items": items, "prev_window": [tm.prev.begin, tm.prev.end] if tm.prev is not None else None,
            "not_compared": reason}


def annotate(d: DimResult, tm: Optional[TimeModel], th) -> DimResult:
    """Load Profile 加上时间模型那一行、JSON 明细与解析/计划发现;返回新的 DimResult,不改传入的那个。"""
    line = footer_line(tm)
    if not line:
        return d
    found = parse_plan_finding(tm, th)
    return dataclasses.replace(
        d, footer="\n".join(x for x in (d.footer, line) if x),
        notes=dict(d.notes, time_model=_notes(tm)),
        findings=[*d.findings, found] if found is not None else list(d.findings))
