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
