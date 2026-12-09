"""实例环境深挖并发采集器(两段式:指纹秒级复用 + 首次/变更并发建档)。

严格遵守单项降级契约:
  - 并发度默认 max_workers=4,单项超时默认 10s;
  - 任意单项报错、未登记或超时仅记录到 monitor_layer.skipped_items,绝不中断登录或诊断;
  - 本地知识库若已接入则顺带匹配实例画像、规范、基线与适用缺陷;未接入时静默返回空上下文。
"""
from __future__ import annotations

import datetime
import sys
import time
from dataclasses import replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .. import io_util
from ..config import Connection
from ..grmp.safe_call import SafeResult, safe_run
from . import apps as app_conns
from . import parsers, store
from .expectations import derive_expectations
from .schema import (
    SCHEMA_VERSION,
    EnvFingerprint,
    EnvProfile,
    KbContext,
    RecentChangesSummary,
    VersionLayer,
)

DEFAULT_ITEM_TIMEOUT_S = 10.0
DEFAULT_MAX_WORKERS = 4
APP_CONNECTIONS = app_conns.SCRIPT
APP_CONN_LIMIT = 50


def _fetch_app_connections(runner: Any) -> SafeResult:
    return safe_run(runner, APP_CONNECTIONS, {"limit": APP_CONN_LIMIT})


def _refresh_app_connections(profile: EnvProfile, res: Optional[SafeResult]) -> EnvProfile:
    """复用缓存时重采的连接分布叠到这次返回的档案上(v1.6.1)。

    连接分布变化快,几天前的快照会误导;这条在 postgres 库执行,很便宜。重采结果**不落盘**:落盘的连接分布
    保持建档时的快照,--status 读回来照常标「不是此刻」。重采失败时退回缓存快照,跳过项写明原因,摘要同样标「不是此刻」。
    """
    if res is None:
        return profile
    tag = APP_CONNECTIONS + ":"
    skipped = tuple(s for s in profile.monitor_layer.skipped_items if not s.startswith(tag))
    if res.ok:
        config = replace(profile.config_layer, apps=app_conns.parse_app_rows(res.rows), apps_live=True)
        return replace(profile, config_layer=config, monitor_layer=replace(profile.monitor_layer, skipped_items=skipped))
    config = replace(profile.config_layer, apps_live=False)
    monitor = replace(profile.monitor_layer, skipped_items=skipped + (tag + (res.reason or "采集失败"),))
    return replace(profile, config_layer=config, monitor_layer=monitor)


def _load_kb_context(conn: Connection, version: VersionLayer) -> Tuple[KbContext, Tuple[str, ...]]:
    """只读方式检索本地知识库画像、规范、基线与适用缺陷;未接入或失败时静默返回空对象。"""
    try:
        from ..kb import catalog as kbcat
        from ..kb import config as kbcfg
        from ..kb import versions as kbver
        kb_dir = kbcfg.resolve_kb_dir(None)
        if not kb_dir.is_dir():
            return KbContext(), ()
        cat = kbcat.load(kb_dir, with_docsets=False)
    except (OSError, ValueError, RuntimeError) as exc:
        print("warn: 环境建档前置读取知识库失败(%s)" % exc, file=sys.stderr)
        return KbContext(), ()
    alias_hint = conn.database or conn.name
    matched_entry = kbcat.profile_for_alias(cat, alias_hint) or kbcat.profile_for_alias(cat, conn.name)
    prof_meta: Dict[str, Any] = dict(matched_entry.meta) if matched_entry is not None else {}
    if version.product and not prof_meta.get("product"):
        prof_meta["product"] = version.product
    if version.patch and not prof_meta.get("version"):
        prof_meta["version"] = version.patch
    rules = tuple(
        e.id for e in cat.of_type("norm", "errata")
        if kbver.judge(e.meta, prof_meta).state == kbver.APPLICABLE
    )[:20]
    baselines = tuple(
        e.id for e in cat.of_type("baseline")
        if kbver.judge(e.meta, prof_meta).state == kbver.APPLICABLE
    )[:20]
    defects: List[str] = []
    for e in cat.of_type("defect"):
        verdict = kbver.defect_verdict(e.meta, prof_meta)
        if "受影响" in verdict and "不受影响" not in verdict and "是否受影响未知" not in verdict:
            defects.append(e.id)
    return (
        KbContext(
            profile_id=matched_entry.id if matched_entry is not None else "",
            system=str(prof_meta.get("system") or ""),
            applied_rules=rules,
            matched_baselines=baselines,
            matched_defects=tuple(defects),
        ),
        tuple(defects),
    )


def _restarted_within_24h(start_time: str, db_now: str = "") -> bool:
    if not start_time:
        return False
    try:
        started = datetime.datetime.strptime(start_time[:19], "%Y-%m-%d %H:%M:%S")
        ref_now = (
            datetime.datetime.strptime(db_now[:19], "%Y-%m-%d %H:%M:%S")
            if db_now else datetime.datetime.now()
        )
        return 0.0 <= (ref_now - started).total_seconds() < 86400
    except ValueError:
        return False


def _run_concurrent(
    tasks: Mapping[str, Callable[[], SafeResult]],
    *,
    max_workers: int,
    timeout_s: float,
) -> Tuple[Dict[str, SafeResult], List[str]]:
    """使用守护线程并发执行多个单项查询(整批共享总截止时间);超时不阻塞进程退出。"""
    results, _timed_out = io_util.run_daemon_tasks(
        tasks,
        max_workers=max(1, int(max_workers)),
        timeout_s=max(0.0, float(timeout_s)),
        on_error=lambda name, exc: SafeResult(script=name, ok=False, error=str(exc).splitlines()[0][:120]),
        on_timeout=lambda name, budget: SafeResult(script=name, ok=False, error="超时(>%.0fs)" % budget),
    )
    skipped = [
        "%s:%s" % (name, res.reason or "失败")
        for name, res in results.items()
        if not res.ok
    ]
    return results, sorted(skipped)


def _build_tasks(runner: Any, top_limit: int) -> Dict[str, Callable[[], SafeResult]]:
    return {
        "env.version_probe": lambda: safe_run(runner, "env.version_probe"),
        "login.account_privs": lambda: safe_run(runner, "login.account_privs"),
        "config.settings": lambda: safe_run(runner, "config.settings"),
        "env.os_runtime": lambda: safe_run(runner, "env.os_runtime"),
        "health.replication": lambda: safe_run(runner, "health.replication"),
        "health.wal_slots": lambda: safe_run(runner, "health.wal_slots"),
        "health.storage": lambda: safe_run(runner, "health.storage"),
        "env.top_tables": lambda: safe_run(runner, "env.top_tables", {"limit": top_limit}),
        APP_CONNECTIONS: lambda: _fetch_app_connections(runner),
        "env.scheduled_jobs": lambda: safe_run(runner, "env.scheduled_jobs", {"limit": 50}),
        "env.obs_coverage": lambda: safe_run(runner, "env.obs_coverage"),
        "env.wdr_coverage": lambda: safe_run(runner, "env.wdr_coverage"),
        "change.recent_ddl": lambda: safe_run(runner, "change.recent_ddl", {"hours": 24, "limit": 50}),
        "change.recent_stats": lambda: safe_run(runner, "change.recent_stats", {"hours": 24, "limit": 50}),
    }


def _probe_db_now(probe_res: SafeResult) -> str:
    if not probe_res.ok:
        return ""
    for r in probe_res.rows:
        if str(r.get("item") or "").strip() == "db_now":
            return str(r.get("val") or "").strip()
    return ""


def collect_env_profile(
    runner: Any,
    conn: Connection,
    *,
    fingerprint: Optional[EnvFingerprint] = None,
    fp_res: Optional[SafeResult] = None,
    timeout_s: float = DEFAULT_ITEM_TIMEOUT_S,
    max_workers: int = DEFAULT_MAX_WORKERS,
    top_limit: int = 20,
) -> EnvProfile:
    """并发采集四层环境档案 + 本地知识库前置上下文 + 行为预期推导。"""
    deadline = time.monotonic() + max(0.0, timeout_s)
    tasks = _build_tasks(runner, top_limit)
    if fingerprint is None and fp_res is None:
        tasks = {"env.fingerprint": lambda: safe_run(runner, "env.fingerprint"), **tasks}
    res_map, skipped = _run_concurrent(tasks, max_workers=max_workers, timeout_s=deadline - time.monotonic())
    if "env.fingerprint" in res_map:
        fp_res = res_map["env.fingerprint"]
    elif fp_res is not None and not fp_res.ok:
        skipped.append("env.fingerprint:%s" % (fp_res.reason or "失败"))
    if fingerprint is None and fp_res is not None:
        fingerprint = parsers.parse_fingerprint(fp_res)

    wdr_cov = res_map["env.wdr_coverage"]
    wdr_series_res: Optional[SafeResult] = None
    if wdr_cov.ok and wdr_cov.rows:
        min_s = parsers.to_int(wdr_cov.rows[0].get("min_snap_id"))
        max_s = parsers.to_int(wdr_cov.rows[0].get("max_snap_id"))
        if max_s > min_s > 0:
            begin_s = max(min_s, max_s - 48)
            series, series_skipped = _run_concurrent(
                {"env.wdr_load_series": lambda: safe_run(runner, "env.wdr_load_series",
                                                        {"begin_snap": begin_s, "end_snap": max_s})},
                max_workers=1, timeout_s=deadline - time.monotonic(),
            )
            wdr_series_res = series["env.wdr_load_series"]
            skipped.extend(series_skipped)

    version_layer = parsers.parse_version_layer(
        conn, fingerprint, res_map["env.version_probe"], res_map["login.account_privs"],
        settings_res=res_map["config.settings"],
    )
    kb_ctx, kb_defects = _load_kb_context(conn, version_layer)
    if kb_defects:
        version_layer = replace(version_layer, known_defects=kb_defects)
    param_layer = parsers.build_param_layer(res_map["config.settings"])
    config_layer = parsers.parse_config_layer(
        conn,
        res_map["env.os_runtime"], res_map["health.replication"], res_map["health.wal_slots"],
        res_map["health.storage"], res_map["env.top_tables"], res_map["env.app_connections"],
        res_map["env.scheduled_jobs"],
    )
    monitor_layer = parsers.parse_monitor_layer(res_map["env.obs_coverage"], wdr_cov, wdr_series_res, skipped)
    db_now = _probe_db_now(res_map["env.version_probe"])
    recent_changes = RecentChangesSummary(
        restarted_within_24h=_restarted_within_24h(fingerprint.start_time if fingerprint else "", db_now=db_now),
        ddl_count_24h=len(res_map["change.recent_ddl"].rows) if res_map["change.recent_ddl"].ok else 0,
        stats_count_24h=len(res_map["change.recent_stats"].rows) if res_map["change.recent_stats"].ok else 0,
    )
    expectations = derive_expectations(version_layer, param_layer, config_layer, monitor_layer)
    alias_name = conn.name if (conn.name and not conn.name.startswith("api/")) else (conn.database or conn.name or "")
    summary = parsers.build_summary_line(version_layer, config_layer, monitor_layer, alias=alias_name)
    return EnvProfile(
        schema_version=SCHEMA_VERSION,
        instance_key=store.instance_key_for(conn),
        built_at=datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        fingerprint=fingerprint or EnvFingerprint(),
        version_layer=version_layer,
        param_layer=param_layer,
        config_layer=config_layer,
        monitor_layer=monitor_layer,
        kb_context=kb_ctx,
        recent_changes_summary=recent_changes,
        expectations=expectations,
        summary_line=summary,
    )


def _refresh_business_tables(cached: EnvProfile, tables: SafeResult) -> EnvProfile:
    """保留实例级档案的原始有效期，按业务库本次采样重算表级预期。"""
    config = replace(cached.config_layer, top_tables=parsers.parse_top_tables(tables))
    expectations = derive_expectations(cached.version_layer, cached.param_layer, config, cached.monitor_layer)
    skipped = tuple(item for item in cached.monitor_layer.skipped_items if not item.startswith("env.top_tables:"))
    if not tables.ok:
        skipped += ("env.top_tables:" + (tables.reason or "采集失败"),)
    monitor = replace(cached.monitor_layer, skipped_items=skipped)
    return replace(cached, config_layer=config, expectations=expectations, monitor_layer=monitor)


def build_or_reuse_profile(
    runner: Any,
    conn: Connection,
    *,
    force_refresh: bool = False,
    timeout_s: float = DEFAULT_ITEM_TIMEOUT_S,
    max_workers: int = DEFAULT_MAX_WORKERS,
) -> Tuple[EnvProfile, bool]:
    """优先用轻量指纹 env.fingerprint 比对本地缓存;未变直接复用,指纹失败且有旧缓存时保留旧缓存并标注未校验。"""
    deadline = time.monotonic() + max(0.0, timeout_s)
    key = store.instance_key_for(conn)
    cached = None if force_refresh else store.load_profile(key)
    tasks = {"env.fingerprint": lambda: safe_run(runner, "env.fingerprint")}
    target = conn.route_db or conn.database or "postgres"
    if cached is not None and target != "postgres":
        tasks["env.top_tables"] = lambda: safe_run(runner, "env.top_tables", {"limit": 20})
    if cached is not None:
        # v1.6.1:连接分布变化快,复用缓存时与指纹一起重采(见 _refresh_app_connections)
        tasks[APP_CONNECTIONS] = lambda: _fetch_app_connections(runner)
    probe, _ = _run_concurrent(tasks, max_workers=max_workers, timeout_s=deadline - time.monotonic())
    fp_res = probe["env.fingerprint"]
    live_fp = parsers.parse_fingerprint(fp_res)
    if cached is not None and (not fp_res.ok or store.fingerprint_matches(cached, live_fp)):
        updated = _refresh_business_tables(cached, probe["env.top_tables"]) if "env.top_tables" in probe else cached
        if updated != cached:
            store.save_profile(updated)
        reused = updated == cached
        # 重采的连接分布只叠在这次返回的档案上(已落盘的保持建档时快照),不影响「复用缓存」的判定
        updated = _refresh_app_connections(updated, probe.get(APP_CONNECTIONS))
        if not fp_res.ok:
            tag = "（指纹未校验）"
            summary = updated.summary_line if tag in updated.summary_line else updated.summary_line + tag
            return replace(updated, summary_line=summary), True
        return updated, reused
    profile = collect_env_profile(
        runner, conn, fingerprint=live_fp, fp_res=fp_res,
        timeout_s=max(0.0, deadline - time.monotonic()), max_workers=max_workers,
    )
    store.save_profile(profile)
    return profile, False
