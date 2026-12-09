"""数据库侧正常(db_normal)时的关键指标:只用此刻或所问时段的已证实实测。

累计榜(triage.top_sql)是自统计重置以来的总量,不对应此刻或所问时段,首诊只把它记成背景,这里也不拿它充数;
动态内存峰值(triage.window_memory)是实例启动以来的最大值、没有时间,同样不对应所问时段。
一条可用实测都没有时不下「数据库侧正常」的结论:首诊模板改交 inconclusive 并写明缺口(summary),
证据门的兜底在关键指标里写明缺口(corrections)。两处共用这一份口径。
"""
from __future__ import annotations

from typing import Any, Iterable, Tuple

from .winprobe import TASK_ACTIVE, TASK_WDR

# 此刻:会话采样 / 等待占比 / 耗时速率;所问时段:语句记录、两窗之间的计数器增量、每分钟活跃会话、快照对计数增量
SOURCES = ("triage.time_model", "triage.sql_window_current", "triage.sql_delta", TASK_ACTIVE, TASK_WDR)
MISSING = "本次没有取得能说明此刻或所问时段状态的已证实实测；累计榜是自统计重置以来的总量，只作背景，不作关键指标"


def current(items: Iterable[Any]) -> Tuple[str, ...]:
    """items 是首诊证据或台账条目(都有 source / kind / confirmed / summary),返回可作关键指标的摘要。"""
    return tuple(it.summary for it in items
                 if it.source in SOURCES and it.kind == "measured" and it.confirmed and it.summary)


def key_metrics(items: Iterable[Any]) -> Tuple[str, ...]:
    """同 current;一条都没有时返回 (MISSING,),如实写缺。"""
    return current(items) or (MISSING,)
