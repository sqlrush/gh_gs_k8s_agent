"""主诊、变更追溯、确证风险量化与应急留证白名单查询封装(单项失败自动降级)。"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from typing import Any, Sequence, Tuple

from common.grmp.safe_call import SafeResult, safe_run

WDR_WAIT_SERIES = "diag.wdr_wait_series"
SQL_PLAN_DRIFT = "diag.sql_plan_drift"
SQL_BASELINE_COMPARE = "diag.sql_baseline_compare"
TABLE_IMPACT = "diag.table_impact"
XACT_ROLLBACK_RISK = "diag.xact_rollback_risk"
RECENT_DDL = "change.recent_ddl"
RECENT_STATS = "change.recent_stats"
CONFIG_DIFF = "change.config_diff"
EMERGENCY_SNAPSHOT = "emergency.snapshot_capture"
# v1.7.0 巡检拐点定位:分钟级序列(活跃会话按等待事件 / 按语句,语句历史按分钟)
ASP_WAIT_SERIES = "diag.asp_wait_series"
ASP_SQL_SERIES = "diag.asp_sql_series"
STMT_HIST_SERIES = "diag.stmt_hist_series"
# 分钟级序列一次最多取多少行:按分钟 × 等待事件(或语句)摊开,两小时、十几种等待约一两千行
SERIES_ROW_LIMIT = 2000
# 按语句的序列只看时段内采样最多的前几条:拐点前后先冒出来的语句一定在采样多的里面
SERIES_TOP_SQL = 10

DIAG_SCRIPTS: Tuple[str, ...] = (
    WDR_WAIT_SERIES,
    SQL_PLAN_DRIFT,
    SQL_BASELINE_COMPARE,
    TABLE_IMPACT,
    XACT_ROLLBACK_RISK,
    RECENT_DDL,
    RECENT_STATS,
    CONFIG_DIFF,
    EMERGENCY_SNAPSHOT,
    ASP_WAIT_SERIES,
    ASP_SQL_SERIES,
    STMT_HIST_SERIES,
)


_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9_$]+$")


def _quote_table_names(names: Sequence[str]) -> str:
    """规范化表名列表为纯逗号分隔串(供 diag.table_impact 使用 string_to_array 安全匹配)。"""
    cleaned = []
    for raw in names:
        item = str(raw).strip().strip("'\"").split(".")[-1].strip()
        if item and _SAFE_IDENT_RE.match(item):
            cleaned.append(item)
    return ",".join(cleaned)


def fetch_wdr_wait_series(runner: Any, begin_snap: int, end_snap: int) -> SafeResult:
    return safe_run(
        runner,
        WDR_WAIT_SERIES,
        {"begin_snap": int(begin_snap), "end_snap": int(end_snap)},
    )


def fetch_sql_plan_drift(
    runner: Any,
    begin_time: str,
    end_time: str,
    limit: int = 20,
) -> SafeResult:
    return safe_run(
        runner,
        SQL_PLAN_DRIFT,
        {"begin_time": str(begin_time), "end_time": str(end_time), "limit": int(limit)},
    )


def fetch_sql_baseline_compare(
    runner: Any,
    cur_b: int,
    cur_e: int,
    base_b: int,
    base_e: int,
    limit: int = 20,
) -> SafeResult:
    return safe_run(
        runner,
        SQL_BASELINE_COMPARE,
        {
            "cur_b": int(cur_b),
            "cur_e": int(cur_e),
            "base_b": int(base_b),
            "base_e": int(base_e),
            "limit": int(limit),
        },
    )


def fetch_table_impact(runner: Any, names: Sequence[str]) -> SafeResult:
    quoted = _quote_table_names(names)
    if not quoted:
        return SafeResult(script=TABLE_IMPACT, ok=False, skipped_reason="未提供待检查表名")
    return safe_run(runner, TABLE_IMPACT, {"names": quoted})


def fetch_xact_rollback_risk(runner: Any, pid: int) -> SafeResult:
    return safe_run(runner, XACT_ROLLBACK_RISK, {"pid": int(pid)})


def fetch_recent_ddl(runner: Any, hours: int = 24, limit: int = 50) -> SafeResult:
    return safe_run(runner, RECENT_DDL, {"hours": int(hours), "limit": int(limit)})


def fetch_recent_stats(runner: Any, hours: int = 24, limit: int = 50) -> SafeResult:
    return safe_run(runner, RECENT_STATS, {"hours": int(hours), "limit": int(limit)})


def fetch_config_diff(runner: Any, begin_snap: int, end_snap: int) -> SafeResult:
    return safe_run(
        runner,
        CONFIG_DIFF,
        {"begin_snap": int(begin_snap), "end_snap": int(end_snap)},
    )


def capture_emergency_snapshot(runner: Any, limit: int = 50) -> SafeResult:
    return safe_run(runner, EMERGENCY_SNAPSHOT, {"limit": int(limit)})


def fetch_asp_wait_series(runner: Any, begin_time: str, end_time: str,
                          limit: int = SERIES_ROW_LIMIT) -> SafeResult:
    """时段内按分钟、按等待事件的活跃会话(gs_asp 落表样本)。"""
    return safe_run(runner, ASP_WAIT_SERIES,
                    {"begin_time": str(begin_time), "end_time": str(end_time), "limit": int(limit)})


def fetch_asp_sql_series(runner: Any, begin_time: str, end_time: str, top: int = SERIES_TOP_SQL,
                         limit: int = SERIES_ROW_LIMIT) -> SafeResult:
    """时段内按分钟、按语句的活跃会话(只取采样最多的前 top 条语句)。"""
    return safe_run(runner, ASP_SQL_SERIES, {"begin_time": str(begin_time), "end_time": str(end_time),
                                             "top": int(top), "limit": int(limit)})


def fetch_stmt_hist_series(runner: Any, begin_time: str, end_time: str,
                           limit: int = SERIES_ROW_LIMIT) -> SafeResult:
    """时段内按分钟的语句历史:记下的条数、慢语句条数、平均与合计耗时。"""
    return safe_run(runner, STMT_HIST_SERIES,
                    {"begin_time": str(begin_time), "end_time": str(end_time), "limit": int(limit)})
