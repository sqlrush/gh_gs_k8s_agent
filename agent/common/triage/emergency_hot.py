"""应急止血快报(diagnose.py emergency)里的「此刻热点」与累计榜背景(1.6.2)。

**为什么要改。** 快报原先写「头号热点 SQL」,取的是 topsql.top_sql 按总耗时排的第一条 —— 那是自统计重置以来的
累计值,常常是 COMMIT 这类一直在跑的事务控制语句,不是此刻的热点;此刻在 CPU 上的会话集中在哪条语句、有没有
一拨拼常量的会话,快报正文都没有,注意力被引到累计榜第一上。

**现在怎么写。** 此刻热点从同一份会话采样里算,与首诊同一口径:在 CPU 上的会话集中在哪条语句
(cpu_rank.session_evidence,拼常量那一拨不计入分母)、同一应用拼常量的一拨(session_mix.cohort_evidence)。
累计榜去掉事务控制(慢到过门槛的 COMMIT 除外)与运维语句后取第一条,写明是累计值、只作背景。
会话采样的阻塞源头与「其余业务会话停在哪」由 common/emergency.py 给出,这里不重复。
"""
from __future__ import annotations

from typing import Any, List, Mapping, Optional, Sequence

from . import cpu_rank, session_mix
from .sql_delta import is_maintenance_sql, is_txn_control

TOP_LIMIT = 10               # 累计榜取这么多条,去掉事务控制与运维语句后取第一条
QUERY_BRIEF_CHARS = 60


def _num(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def cumulative_top(top_rows: Sequence[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    for row in top_rows or ():
        query = str(row.get("query") or "")
        if is_maintenance_sql(query) or is_txn_control(query, _num(row.get("avg_ms")), _num(row.get("calls"))):
            continue
        return row
    return None


def hot_lines(snapshot_rows: Sequence[Mapping[str, Any]], top_rows: Sequence[Mapping[str, Any]]) -> List[str]:
    series = [list(snapshot_rows)] if snapshot_rows else []
    lines = []
    cpu = cpu_rank.session_evidence(series, exclude=session_mix.cohort_filter(series))
    if cpu:
        lines.append("- **此刻 CPU 热点语句**：" + cpu[0]["summary"])
    cohort = session_mix.cohort_evidence(series)
    if cohort:
        lines.append("- **此刻拼常量的一拨会话**：" + cohort[0]["summary"])
    top = cumulative_top(top_rows)
    if top is not None:
        total = top.get("total_sec") if top.get("total_sec") not in (None, "") else top.get("total_elapse_time", "-")
        query = " ".join(str(top.get("query") or "").split())[:QUERY_BRIEF_CHARS]
        lines.append("- **累计耗时第一（自统计重置以来的累计值，不对应此刻，只作背景）**：sql_id=%s（累计总耗时 %s 秒）%s"
                     % (top.get("unique_sql_id", "-"), total, "，语句 " + query if query else ""))
    return lines
