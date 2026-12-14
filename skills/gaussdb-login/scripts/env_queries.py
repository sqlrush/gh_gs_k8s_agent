"""环境深挖与账号权限白名单查询封装(单项失败自动降级)。"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from typing import Any, Dict, Optional, Tuple

from common.grmp.safe_call import SafeResult, safe_run

ACCOUNT_PRIVS = "login.account_privs"
VERSION_PROBE = "env.version_probe"
FINGERPRINT = "env.fingerprint"
OS_RUNTIME = "env.os_runtime"
TOP_TABLES = "env.top_tables"
APP_CONNECTIONS = "env.app_connections"
SCHEDULED_JOBS = "env.scheduled_jobs"
OBS_COVERAGE = "env.obs_coverage"
WDR_COVERAGE = "env.wdr_coverage"
WDR_LOAD_SERIES = "env.wdr_load_series"

ENV_SCRIPTS: Tuple[str, ...] = (
    ACCOUNT_PRIVS,
    VERSION_PROBE,
    FINGERPRINT,
    OS_RUNTIME,
    TOP_TABLES,
    APP_CONNECTIONS,
    SCHEDULED_JOBS,
    OBS_COVERAGE,
    WDR_COVERAGE,
    WDR_LOAD_SERIES,
)


def fetch_account_privs(runner: Any) -> SafeResult:
    return safe_run(runner, ACCOUNT_PRIVS)


def fetch_version_probe(runner: Any) -> SafeResult:
    return safe_run(runner, VERSION_PROBE)


def fetch_fingerprint(runner: Any) -> SafeResult:
    return safe_run(runner, FINGERPRINT)


def fetch_os_runtime(runner: Any) -> SafeResult:
    return safe_run(runner, OS_RUNTIME)


def fetch_top_tables(runner: Any, limit: int = 20) -> SafeResult:
    return safe_run(runner, TOP_TABLES, {"limit": int(limit)})


def fetch_app_connections(runner: Any, limit: int = 50) -> SafeResult:
    """连接分布。v1.6.1 起每组多 oldest_conn_sec / newest_conn_sec / max_idle_sec 三列(连接建立时间与空闲时长);
    旧白名单取回的行没有这三列,解析与展示统一走 common.env_profile.apps(缺列解析成 None 并写明是旧正文)。"""
    return safe_run(runner, APP_CONNECTIONS, {"limit": int(limit)})


def fetch_scheduled_jobs(runner: Any, limit: int = 50) -> SafeResult:
    return safe_run(runner, SCHEDULED_JOBS, {"limit": int(limit)})


def fetch_obs_coverage(runner: Any) -> SafeResult:
    return safe_run(runner, OBS_COVERAGE)


def fetch_wdr_coverage(runner: Any, *, wdr_enabled: bool = True) -> SafeResult:
    reason = "" if wdr_enabled else "enable_wdr_snapshot=off"
    return safe_run(runner, WDR_COVERAGE, skip_reason=reason)


def fetch_wdr_load_series(runner: Any, begin_snap: int, end_snap: int) -> SafeResult:
    return safe_run(
        runner,
        WDR_LOAD_SERIES,
        {"begin_snap": int(begin_snap), "end_snap": int(end_snap)},
    )


def collect_env_bundle(
    runner: Any,
    *,
    limit: int = 20,
    wdr_enabled: bool = True,
    begin_snap: Optional[int] = None,
    end_snap: Optional[int] = None,
) -> Dict[str, SafeResult]:
    """按单项降级策略批量采集环境深挖所需数据,任一项失败不影响其余项。"""
    results: Dict[str, SafeResult] = {
        ACCOUNT_PRIVS: fetch_account_privs(runner),
        VERSION_PROBE: fetch_version_probe(runner),
        FINGERPRINT: fetch_fingerprint(runner),
        OS_RUNTIME: fetch_os_runtime(runner),
        TOP_TABLES: fetch_top_tables(runner, limit=limit),
        APP_CONNECTIONS: fetch_app_connections(runner, limit=limit),
        SCHEDULED_JOBS: fetch_scheduled_jobs(runner, limit=limit),
        OBS_COVERAGE: fetch_obs_coverage(runner),
        WDR_COVERAGE: fetch_wdr_coverage(runner, wdr_enabled=wdr_enabled),
    }
    if begin_snap is not None and end_snap is not None and wdr_enabled:
        results[WDR_LOAD_SERIES] = fetch_wdr_load_series(runner, begin_snap, end_snap)
    else:
        reason = "未开启 WDR" if not wdr_enabled else "缺少起止快照编号"
        results[WDR_LOAD_SERIES] = SafeResult(script=WDR_LOAD_SERIES, ok=False, skipped_reason=reason)
    return results
