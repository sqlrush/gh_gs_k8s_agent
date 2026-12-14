"""history 的时段回看 · 所问时段开始的语句各用了多少内存(SQL 执行历史 statement_history.used_memory)。

白名单里按内存取执行历史的只有 memanalyze.sql_mem_history(近一天、按 used_memory 降序、只有 limit)。这里把 limit
放大一次取回,再按开始时刻筛出所问时段的。结果按内存降序,所以没取回的语句内存一定不超过取回的最后一名 ——
采满上限时照样能如实写出「时段内其余语句都不超过 X」,「那段时间有没有大内存 SQL」这一问站得住。
时段早于一天前时这条脚本覆盖不到,如实说。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import datetime as _dt
import re
from dataclasses import replace
from typing import List, Optional

from common import access, syssql
from model import DimResult, Finding, Severity, degraded
from thresholds import Thresholds
from util import f, human_mb, i64, summarize_err, trunc

HIST_SCRIPT = "memanalyze.sql_mem_history"
# 一行约 300~450 字节(SQL 文本截 300 字):2000 行约 1 MB,多字节文本最坏约 2 MB。只在时段模式取这么多
SCAN_LIMIT = 2000
DIM_SQL_WINDOW = "时段内语句的内存"
_DAY = _dt.timedelta(days=1)
_TS = "%Y-%m-%d %H:%M:%S"
_QID = re.compile(r"query_id (\S+?)\s")          # wlm._history_dim 的发现措辞「query_id <编号> 执行时用了 …」


def _start(r) -> Optional[_dt.datetime]:
    try:
        return _dt.datetime.strptime(str(r.get("start_time") or "")[:19], _TS)
    except ValueError:
        return None


def _in_window(rows, span) -> List[dict]:
    kept = [r for r in rows if (s := _start(r)) is not None and span.begin <= s <= span.end]
    return syssql.screen(kept, want=len(kept) or 1, sql_id=lambda r: r.get("queryid"),
                         text=lambda r: r.get("query"), user=lambda r: r.get("user_name") or "",
                         shown_chars=300).kept


def _hogs(kept, th: Thresholds) -> List[Finding]:
    return [Finding(DIM_SQL_WINDOW, "MEM_SQL_HOG", Severity.WARN, "SQL 内存用量(执行历史)",
                    human_mb(f(r.get("used_memory"))), ">=%s" % human_mb(th.session_hog_mb),
                    "query_id %s 在所问时段（%s 开始）执行时用了 %s，SQL：%s"
                    % (r.get("queryid"), str(r.get("start_time"))[11:19], human_mb(f(r.get("used_memory"))),
                       trunc(str(r.get("query") or ""), 80)))
            for r in kept if f(r.get("used_memory")) >= th.session_hog_mb]


def _bound_note(rows, kept, th: Thresholds) -> str:
    out = "口径：SQL 执行历史里在所问时段开始、已执行完的语句（只记达到记录门槛的语句）。"
    if len(rows) >= SCAN_LIMIT:
        floor = f(rows[-1].get("used_memory"))
        out += ("这次按上限取了近一天按内存排的前 %d 条，其中时段内 %d 条；没取回的语句内存都不超过 %s（排行最后一名的值）。"
                % (SCAN_LIMIT, len(kept), human_mb(floor)))
    top = max((f(r.get("used_memory")) for r in kept), default=0.0)
    if top < th.session_hog_mb:
        out += "所问时段没有大内存语句（最高 %s，阈值 %s）。" % (human_mb(top), human_mb(th.session_hog_mb))
    return out


def sql_dim(runner, span, now: Optional[_dt.datetime], th: Thresholds, top: int) -> DimResult:
    """所问时段开始的语句,按内存从高到低列前 top 条。"""
    if now is not None and span.end < now - _DAY:
        return degraded(DIM_SQL_WINDOW, "所问时段早于一天前，%s 只覆盖近一天的执行历史，取不到" % HIST_SCRIPT)
    try:
        rows = runner.run(HIST_SCRIPT, {"limit": SCAN_LIMIT}) or []
    except access.QueryError as exc:
        return degraded(DIM_SQL_WINDOW, "SQL 执行历史取不到(%s)" % summarize_err(exc))
    kept = _in_window(rows, span)
    d = DimResult(dimension=DIM_SQL_WINDOW, available=True, source="statement_history，SQL 执行历史的 used_memory",
                  headers=["query_id", "开始时间", "耗时(ms)", "内存(执行历史)", "SQL"])
    for r in kept[:max(1, int(top))]:
        d.rows.append([str(r.get("queryid") or ""), str(r.get("start_time") or "")[:19],
                       str(i64(r.get("duration_ms"))), human_mb(f(r.get("used_memory"))),
                       trunc(str(r.get("query") or ""), 60)])
    d.findings = _hogs(kept, th)
    d.note = _bound_note(rows, kept, th)
    if now is not None and span.begin < now - _DAY:
        d.note += "所问时段的开头早于一天前，那一段不在这条脚本的覆盖范围里。"
    if kept:
        best = kept[0]
        d.headline = ("所问时段 %s 开始的语句 %d 条，内存最高 %s（query_id %s，%s 开始）"
                      % (span.label(), len(kept), human_mb(f(best.get("used_memory"))), best.get("queryid"),
                         str(best.get("start_time"))[11:19]))
    else:
        d.headline = "所问时段 %s 的执行历史里没有记录到语句" % span.label()
    return d


def _outside(fd: Finding, starts, span) -> Finding:
    m = _QID.search(fd.evidence)
    start = starts.get(m.group(1)) if m and fd.code == "MEM_SQL_HOG" else None
    when = _start({"start_time": start}) if start else None
    if when is None or span.begin <= when <= span.end:
        return fd
    return replace(fd, severity=Severity.NOTICE, metric=fd.metric + "，不在所问时段",
                   evidence="%s；它在 %s 开始，不在所问时段 %s 内，和这次冲高对不上，不能当成这次的方向"
                   % (fd.evidence, when.strftime("%m-%d %H:%M"), span.label()))


def demote_outside(l4: DimResult, span) -> DimResult:
    """时段模式下,近一天排行(L4)里开始时刻不在所问时段的大内存语句降为「关注」并写明对不上,返回新对象。
    L4 取自 WLM 视图(没有开始时间一列)时原样返回。"""
    if "开始时间" not in l4.headers:
        return l4
    col = l4.headers.index("开始时间")
    starts = {str(r[0]): str(r[col]) for r in l4.rows if len(r) > col}
    return replace(l4, findings=[_outside(fd, starts, span) for fd in l4.findings])
