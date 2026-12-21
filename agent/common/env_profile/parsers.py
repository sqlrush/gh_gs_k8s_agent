"""环境深挖原始结果行解析器(纯函数,无 IO / 无数据库调用)。"""
from __future__ import annotations

import datetime
import re
import statistics
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..config import Connection
from ..grmp.safe_call import SafeResult
from ..kb import versions as kbversions
from . import apps as app_conns
from . import jobs as env_jobs
from . import standby_map
from . import tables as env_tables
from .expectations import connection_setting, parse_memory_mb, sampled_timeouts
from .schema import (
    VERIFIED_ON_NOTE,
    AccountPrivs,
    ConfigLayer,
    EnvFingerprint,
    EnvProfile,
    MonitorLayer,
    ParamLayer,
    VersionLayer,
)

PARAM_GROUPS: Dict[str, Tuple[str, ...]] = {
    "memory": (
        "max_process_memory", "shared_buffers", "work_mem", "query_mem",
        "maintenance_work_mem", "temp_buffers", "wal_buffers",
    ),
    "connection": (
        "max_connections", "sysadmin_reserved_connections",
        "enable_thread_pool", "thread_pool_attr", "session_timeout",
    ),
    "autovacuum": (
        "autovacuum", "autovacuum_mode", "track_counts", "enable_ustore",
        "autovacuum_max_workers", "autovacuum_naptime",
        "autovacuum_vacuum_threshold", "autovacuum_vacuum_scale_factor",
        "autovacuum_analyze_threshold", "autovacuum_analyze_scale_factor",
    ),
    "checkpoint_wal": (
        "synchronous_commit", "checkpoint_timeout", "checkpoint_segments",
        "checkpoint_completion_target", "archive_mode", "fsync", "full_page_writes",
    ),
    "optimizer": (
        "enable_codegen", "enable_pbe_optimization", "enable_cachedplan_mgr",
        "lc_collate", "lc_ctype", "query_dop", "default_statistics_target",
    ),
    "timeout": (
        "lockwait_timeout", "update_lockwait_timeout",
        "idle_in_transaction_session_timeout", "statement_timeout", "deadlock_timeout",
    ),
    "observability": (
        "enable_wdr_snapshot", "wdr_snapshot_interval", "wdr_snapshot_retention_days",
        "enable_asp", "enable_stmt_track", "track_stmt_stat_level",
        "enable_resource_track", "resource_track_level", "track_functions",
    ),
}
_GROUP_BY_PARAM = {p: g for g, ps in PARAM_GROUPS.items() for p in ps}


def to_int(val: Any, default: int = 0) -> int:
    try:
        return int(float(str(val).strip()))
    except (TypeError, ValueError):
        return default


def to_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(str(val).strip())
    except (TypeError, ValueError):
        return default


def to_bool(val: Any) -> bool:
    return str(val or "").strip().lower() in ("1", "t", "true", "yes", "on")


def parse_version_meta(raw: str) -> Tuple[str, str, str]:
    """把 version() 原始串解析为 (product, major, patch)。"""
    text = " ".join(str(raw or "").split())
    # 发布号的写法与知识库版本比较同一套(kb/versions.py):SPC 不分大小写、字母后缀(SPC2000b)保留
    m = re.search(r"(GaussDB\s+Kernel|GaussDB|openGauss-lite|openGauss|MogDB)\s+(%s)" % kbversions.RELEASE, text, re.I)
    if not m:
        return ("PostgreSQL", "", text[:60]) if "postgresql" in text.lower() else ("", "", text[:60])
    prod_raw, patch = m.group(1), kbversions.kernel_release(m.group(0))
    low = prod_raw.lower()
    product = "GaussDB" if "gaussdb" in low else ("openGauss" if "opengauss" in low else prod_raw)
    nums = re.findall(r"\d+", patch)
    major = ".".join(nums[:2]) if len(nums) >= 2 else (nums[0] if nums else "")
    return product, major, patch


def _fmt_kb(kb: int) -> str:
    if kb % (1024 * 1024) == 0:
        return "%dGB" % (kb // (1024 * 1024))
    if kb % 1024 == 0:
        return "%dMB" % (kb // 1024)
    return "%dkB" % kb


def format_guc_value(setting: str, unit: str) -> str:
    val = str(setting or "").strip()
    u = str(unit or "").strip()
    if not val or not u or not re.fullmatch(r"-?[0-9]+", val):
        return val
    num = int(val)
    if num == 0:
        return "0"
    if u == "8kB":
        return _fmt_kb(num * 8)
    if u == "kB":
        return _fmt_kb(num)
    return "%s%s" % (val, u)


def parse_fingerprint(res: SafeResult) -> Optional[EnvFingerprint]:
    if not res.ok or not res.rows:
        return None
    r = res.rows[0]
    return EnvFingerprint(
        version_raw=str(r.get("version") or ""),
        start_time=str(r.get("start_time") or ""),
        in_recovery=to_bool(r.get("in_recovery")),
        nondefault_guc_cnt=to_int(r.get("nondefault_guc_cnt")),
        guc_md5=str(r.get("guc_md5") or ""),
        stats_reset=str(r.get("stats_reset") or ""),
    )


def build_param_layer(res: SafeResult) -> ParamLayer:
    if not res.ok:
        return ParamLayer()
    groups: Dict[str, Dict[str, str]] = {g: {} for g in PARAM_GROUPS}
    nondefault: List[Dict[str, Any]] = []
    for r in res.rows:
        name = str(r.get("name") or "").strip()
        if not name:
            continue
        unit = str(r.get("unit") or "").strip()
        setting = format_guc_value(str(r.get("setting") or ""), unit)
        boot = format_guc_value(str(r.get("boot_val") or ""), unit)
        grp = _GROUP_BY_PARAM.get(name)
        if grp:
            groups[grp][name] = setting
        source = str(r.get("source") or "").strip().lower()
        if source and source != "default":
            nondefault.append({
                "name": name, "setting": setting, "boot_val": boot,
                "context": str(r.get("context") or ""), "source": source, "kb_spec": None, "deviates_kb": False,
            })
    return ParamLayer(groups={g: v for g, v in groups.items() if v}, nondefault_params=tuple(nondefault))


def parse_version_layer(
    conn: Connection,
    fp: Optional[EnvFingerprint],
    probe_res: SafeResult,
    priv_res: SafeResult,
    settings_res: Optional[SafeResult] = None,
) -> VersionLayer:
    raw_ver = fp.version_raw if fp else ""
    in_rec = fp.in_recovery if fp else False
    caps: Dict[str, bool] = {}
    db_collates: Dict[str, str] = {}
    db_compats: Dict[str, str] = {}
    db_tz = ""
    if probe_res.ok:
        for r in probe_res.rows:
            item = str(r.get("item") or "").strip()
            val = str(r.get("val") or "").strip()
            if item == "version" and val:
                raw_ver = val
            elif item == "in_recovery":
                in_rec = to_bool(val)
            elif item == "timezone" and val:
                db_tz = val
            elif item.startswith("db_collate:") and val:
                db_collates[item[len("db_collate:"):].lower()] = val
            elif item.startswith("db_compat:") and val:
                db_compats[item[len("db_compat:"):].lower()] = val.upper()
            elif item.startswith(("rel:", "col:", "func:")):
                caps[item] = True
    target_db = (getattr(conn, "route_db", "") or getattr(conn, "database", "") or "postgres").strip().lower()
    target_collate = db_collates.get(target_db) or db_collates.get("postgres") or ""
    privs = AccountPrivs()
    if priv_res.ok and priv_res.rows:
        p = priv_res.rows[0]
        privs = AccountPrivs.from_dict({
            "rolname": p.get("rolname"), "is_super": p.get("is_super"),
            "sysadmin": p.get("is_sysadmin"), "monadmin": p.get("is_monadmin"),
            "opradmin": p.get("is_opradmin"), "auditadmin": p.get("is_auditadmin"),
            "replication": p.get("is_replication"), "can_dbe_perf": p.get("can_dbe_perf"),
            "can_snapshot": p.get("can_snapshot"), "member_of": p.get("member_of"),
        })
    compat = str(getattr(conn, "compat", "") or "").strip().upper() or db_compats.get(target_db, "")
    lctn = str(getattr(conn, "lctn", "") or "").strip()
    if settings_res is not None and settings_res.ok:
        for r in settings_res.rows:
            sname = str(r.get("name") or "").strip().lower()
            if not compat and sname == "sql_compatibility":
                compat = str(r.get("setting") or "").strip().upper()
            elif not lctn and sname == "lower_case_table_names":
                lctn = str(r.get("setting") or "").strip()
    product, major, patch = parse_version_meta(raw_ver)
    role = "standby" if in_rec else ("primary" if (fp is not None or probe_res.ok) else "unknown")
    return VersionLayer(
        product=product, major=major, patch=patch, deployment="centralized",
        compat_mode=compat,
        lctn=lctn,
        role=role, account=privs.rolname or str(getattr(conn, "user", "") or ""),
        privs=privs, capabilities=caps, verified_on=VERIFIED_ON_NOTE,
        db_collate=target_collate, db_timezone=db_tz,
    )


def parse_os_runtime(res: SafeResult) -> Dict[str, Any]:
    if not res.ok or not res.rows:
        return {}
    raw = {str(r.get("name") or "").upper(): r.get("value") for r in res.rows}
    out: Dict[str, Any] = {}
    if "NUM_CPUS" in raw:
        out["num_cpus"] = to_int(raw["NUM_CPUS"])
    if "PHYSICAL_MEMORY_BYTES" in raw:
        out["physical_memory_bytes"] = to_int(raw["PHYSICAL_MEMORY_BYTES"])
    if "LOAD" in raw:
        out["load"] = round(to_float(raw["LOAD"]), 2)
    for key in ("BUSY_TIME", "IDLE_TIME", "IOWAIT_TIME"):
        if key in raw:
            out[key.lower()] = to_int(raw[key])
    return out


def parse_top_tables(tables_res: SafeResult) -> Tuple[Dict[str, Any], ...]:
    """解析本次业务库的大表目录，保留表选项及规划器行数的采样范围。"""
    tables_list: List[Dict[str, Any]] = []
    for r in (tables_res.rows if tables_res.ok else ()):
        entry: Dict[str, Any] = {
            "schema": str(r.get("schema_name") or ""), "table": str(r.get("table_name") or ""),
            "total_bytes": to_int(r.get("total_bytes")), "n_live_tup": to_int(r.get("n_live_tup")),
            "n_dead_tup": to_int(r.get("n_dead_tup")), "reloptions": str(r.get("reloptions") or ""),
        }
        if "est_rows" in r and r.get("est_rows") not in (None, ""):
            entry["est_rows"] = to_int(r.get("est_rows"))
        if r.get("table_bytes") not in (None, ""):
            entry["table_bytes"] = to_int(r.get("table_bytes"))     # 本体大小:登录摘要拆「本体 / 索引与大字段」
        tables_list.append(entry)
    return tuple(tables_list)


def parse_config_layer(
    conn: Connection,
    os_res: SafeResult,
    repl_res: SafeResult,
    slots_res: SafeResult,
    stor_res: SafeResult,
    tables_res: SafeResult,
    apps_res: SafeResult,
    jobs_res: SafeResult,
) -> ConfigLayer:
    standbys = [dict(r) for r in repl_res.rows] if repl_res.ok else []
    slots = [dict(r) for r in slots_res.rows] if slots_res.ok else []
    db_size = None
    target_db = conn.route_db or conn.database or "postgres"
    if stor_res.ok:
        for r in stor_res.rows:
            if r.get("kind") == "database" and str(r.get("name") or "").lower() == target_db.lower():
                if r.get("bytes") not in (None, ""):
                    db_size = to_int(r.get("bytes"))
                break
    tables = parse_top_tables(tables_res)
    # v1.6.1:连接建立时间与空闲时长三列一并解析;旧白名单没有这三列时为 None(见 apps.py)
    apps = app_conns.parse_app_rows(apps_res.rows if apps_res.ok else ())
    repl_mode = ("primary_standby" if standbys else "single_node") if repl_res.ok else "unknown"
    return ConfigLayer(
        os_runtime=parse_os_runtime(os_res),
        replication={"mode": repl_mode, "standbys": standbys[:8], "slots": slots[:16]},
        storage={"db_size_bytes": db_size, "disk_free_bytes": None},
        top_tables=tables,
        apps=apps,
        scheduled_jobs=tuple(dict(r) for r in (jobs_res.rows if jobs_res.ok else ())),
    )


def compute_wdr_baselines(rows: Sequence[Mapping[str, str]]) -> Dict[str, Any]:
    if len(rows) < 2:
        return {"source": "generic", "metrics": {}}
    series: Dict[str, List[float]] = {k: [] for k in ("db_time_ms_per_s", "cpu_time_ms_per_s", "data_io_time_ms_per_s", "xact_per_s")}
    for prev, cur in zip(rows[:-1], rows[1:]):
        try:
            t0 = datetime.datetime.strptime(str(prev.get("end_ts") or ""), "%Y-%m-%d %H:%M:%S")
            t1 = datetime.datetime.strptime(str(cur.get("end_ts") or ""), "%Y-%m-%d %H:%M:%S")
            secs = (t1 - t0).total_seconds()
        except ValueError:
            continue
        if secs <= 0:
            continue
        for key, col in (("db_time_ms_per_s", "db_time"), ("cpu_time_ms_per_s", "cpu_time"), ("data_io_time_ms_per_s", "data_io_time")):
            if cur.get(col) in (None, "") or prev.get(col) in (None, ""):
                continue
            diff = to_int(cur.get(col)) - to_int(prev.get(col))
            if diff >= 0:
                series[key].append(round((diff / 1000.0) / secs, 2))
        if all(r.get(c) not in (None, "") for r in (prev, cur) for c in ("xact_commit", "xact_rollback")):
            d_tx = (to_int(cur.get("xact_commit")) + to_int(cur.get("xact_rollback"))) - (
                to_int(prev.get("xact_commit")) + to_int(prev.get("xact_rollback"))
            )
            if d_tx >= 0:
                series["xact_per_s"].append(round(d_tx / secs, 2))
    metrics: Dict[str, Any] = {}
    for key, vals in series.items():
        if vals:
            svals = sorted(vals)
            metrics[key] = {
                "p50": round(statistics.median(svals), 2),
                "p90": svals[min(len(svals) - 1, int(len(svals) * 0.9))],
                "kb_limit": None,
            }
    return {"source": "wdr_7d" if metrics else "generic", "metrics": metrics}


def parse_monitor_layer(
    obs_res: SafeResult,
    wdr_cov_res: SafeResult,
    wdr_series_res: Optional[SafeResult],
    skipped: Sequence[str],
) -> MonitorLayer:
    stmt: Dict[str, Any] = {}
    asp: Dict[str, Any] = {}
    if obs_res.ok:
        for r in obs_res.rows:
            src = str(r.get("src") or "")
            if src == "statement_history":
                stmt = {"rows": to_int(r.get("row_cnt")), "earliest": r.get("earliest") or "", "latest": r.get("latest") or ""}
            elif src == "gs_asp":
                asp = {"rows": to_int(r.get("row_cnt")), "earliest": r.get("earliest") or "", "latest": r.get("latest") or ""}
    if not wdr_cov_res.ok:
        wdr: Dict[str, Any] = {"enabled": None, "status": "unknown", "total_snaps": 0}
    elif wdr_cov_res.rows:
        r = wdr_cov_res.rows[0]
        total = to_int(r.get("total_snaps"))
        wdr = {
            "enabled": total > 0, "status": "ok", "total_snaps": total,
            "min_snap": to_int(r.get("min_snap_id")), "max_snap": to_int(r.get("max_snap_id")),
            "earliest": str(r.get("earliest_ts") or ""), "latest": str(r.get("latest_ts") or ""),
            "snaps_24h": to_int(r.get("snaps_24h")), "snaps_7d": to_int(r.get("snaps_7d")),
        }
    else:
        wdr = {"enabled": False, "status": "ok", "total_snaps": 0}
    baselines = compute_wdr_baselines(wdr_series_res.rows if (wdr_series_res and wdr_series_res.ok) else ())
    return MonitorLayer(wdr=wdr, statement_history=stmt, gs_asp=asp, baselines=baselines, skipped_items=tuple(skipped))


def build_summary_line(
    version: VersionLayer,
    config: ConfigLayer,
    monitor: MonitorLayer,
    *,
    alias: str = "",
) -> str:
    """生成规范第一行环境前提摘要:「[实例名｜]数据库版本，兼容模式，主备」。"""
    head = ("%s %s" % (version.product, version.patch)).strip() or "未知内核"
    parts: List[str] = [head]
    if version.compat_mode:
        parts.append("%s 兼容" % version.compat_mode)
    if version.role == "primary":
        parts.append("主库")
    elif version.role == "standby":
        parts.append("备机")
    env_core = "，".join(parts)
    clean_alias = str(alias or "").strip()
    if clean_alias:
        return "%s｜%s" % (clean_alias, env_core)
    return env_core


def _public_profile(raw: str) -> tuple[str, str]:
    """只复用已知的内核、版本、兼容模式和角色字段，旧摘要的自由文字不上屏。"""
    fields = [part.strip() for part in re.split(r"[,，]", raw)]
    release = kbversions.RELEASE
    kernel = re.match(r"(?:GaussDB(?: Kernel)?|openGauss(?:-lite)?|MogDB|PostgreSQL)"
                      rf"(?:\s+({release}))?(?=$|[\s（(])", fields[0], re.I)
    facts = [kernel[0]] if kernel else []
    version = kernel[1] if kernel else None
    if re.fullmatch(r"\d+(?:\.\d+)+(?:-(?:RC|SP)\d+)?", fields[0], re.I):
        version = fields[0]
        facts.append(version)
    facts += [part for part in fields if re.fullmatch(r"(?:[A-Za-z]{1,12} 兼容|主库|备机|备库)", part)]
    if kernel and (older := re.fullmatch(r"[（(](?:集中式|分布式)/([A-Z]+)模式[)）]\s*(主库|备机|备库)",
                                        fields[0][kernel.end():])):
        facts.extend((older[1] + " 兼容", older[2]))
    return ("，".join(facts), version or facts[0]) if facts else ("", "")


def answer_environment(summary: str, instance_key: str, question: str, *, previous_names: Sequence[str] = (),
                       registered_names: Sequence[str] = ()) -> dict:
    """公开资料只引用建档环境和本题已经指明的目标，不把内部存储键当实例名。

    registered_names 是部署时登记的、指向同一实例 IP 的别名(api 模式):题面用别名点了实例时用它称呼实例,
    同一题问了几个实例时各段的环境句才分得开(v1.7.3,不然几段都是「该实例」,模型只好自己改写)。"""
    parts = re.split(r"[｜|]", summary, maxsplit=1)
    alias, profile = parts if len(parts) == 2 else ("", parts[0])
    if profile.strip() == instance_key:
        return {}
    profile, kernel = _public_profile(profile)
    if not profile:
        return {}
    target, _, database = instance_key.rpartition("__")
    # 直连的键另带端口；只识别原样出现在题面里的 IP，不从键名还原主机名。
    address = re.fullmatch(r"((?:\d{1,3}\.){3}\d{1,3})(?:-\d+)?", target)
    identifiers = []
    for name in (alias.strip(), *registered_names, address[1] if address else "", database if target else ""):
        if name and name not in identifiers and (name in previous_names or
                re.search(r"(?<![\w.-])" + re.escape(name) + r"(?![\w.-])", question, re.ASCII)):
            identifiers.append(name)
    names = [name for name in identifiers if name != database]
    subject = "实例 " + "、".join(names) if names else "该实例"
    if database in identifiers:
        subject += (" 的 " if names else "的 ") + database + " 库"   # 「该实例」是中文主语,后面不留空格
    sentence = "本次核对的是" + subject + "（" + profile + "）。"
    return {"sentence": sentence, "identifiers": identifiers, "kernel": kernel}


def _instance_summary(profile: EnvProfile) -> str:
    extra_bits: List[str] = []
    os_rt = profile.config_layer.os_runtime
    cpus = os_rt.get("num_cpus")
    mem_b = os_rt.get("physical_memory_bytes")
    if cpus and mem_b:
        extra_bits.append("%dC/%.0fGB" % (int(cpus), float(mem_b) / (1024 ** 3)))
    elif cpus:
        extra_bits.append("%dC" % int(cpus))
    snaps = to_int(profile.monitor_layer.wdr.get("total_snaps", 0))
    wdr_status = str(profile.monitor_layer.wdr.get("status") or "")
    if snaps > 0:
        extra_bits.append("WDR %d 快照" % snaps)
    elif wdr_status == "unknown":
        extra_bits.append("WDR 状态未知（采集降级）")
    elif profile.monitor_layer.wdr:
        extra_bits.append("WDR 未开启或无快照")
    suffix = ("（%s）" % "，".join(extra_bits)) if extra_bits else ""
    return "- **实例画像**：%s%s" % (profile.summary_line, suffix)


def _conn_limit_text(params: Mapping[str, Any], threshold: int) -> str:
    """开了线程池时阈值取池大小,它限制的是**同时执行的会话数**,不是连接数。

    线程池模式下一个工作线程轮流服务多个会话,空闲会话不占线程,连接数仍以
    max_connections 为上限。写成「连接上限 <池大小>」会让人以为连接到池大小就满了。
    """
    pool_on = to_bool(params.get("enable_thread_pool"))
    m = re.match(r"^\s*(\d+)", str(params.get("thread_pool_attr") or ""))
    if not pool_on or not m or int(m.group(1)) != threshold:
        return "连接上限 %d" % threshold
    max_conn = str(params.get("max_connections") or "").strip()
    tail = "；连接上限 max_connections=%s" % max_conn if max_conn else ""
    return "线程池 %d 个工作线程（限制同时执行的会话数，空闲会话不占线程%s）" % (threshold, tail)


def _client_conn_limit(params: Any) -> Optional[int]:
    """普通账号可用的连接上限:max_connections − sysadmin_reserved_connections;取不到 max_connections 时 None。
    (线程池的池大小限制的是同时执行的会话数,不是连接数,这里不用它。)"""
    def num(name: str) -> int:
        try:
            return int(float(str(params.get(name) or "0").strip()))
        except ValueError:
            return 0
    max_conn, reserved = num("max_connections"), max(0, num("sysadmin_reserved_connections"))
    if max_conn <= 0:
        return None
    return max_conn - reserved if 0 < max_conn - reserved else max_conn


def _recorded_label(profile: EnvProfile, from_cache: bool) -> str:
    """定时作业、大表这两行的时刻标签:复用缓存或读落盘档案时是建档时的记录。"""
    if not from_cache:
        return ""
    try:
        stamp = datetime.datetime.fromisoformat(str(profile.built_at or "")).strftime("%m-%d %H:%M")
    except ValueError:
        return "建档时的记录"
    return "建档时 %s 的记录" % stamp


def _jobs_and_tables(profile: EnvProfile, from_cache: bool, database: str) -> List[str]:
    """定时作业(env.scheduled_jobs)与业务库大表(env.top_tables):建档时采了、原先只进档案文件的两项。"""
    label = _recorded_label(profile, from_cache)
    lines: List[str] = []
    if not any(s.startswith(env_jobs.SCRIPT + ":") for s in profile.monitor_layer.skipped_items):
        lines.append(env_jobs.summary_line(profile.config_layer.scheduled_jobs, label=label))
    tables_line = env_tables.summary_line(profile.config_layer.top_tables, database=database, label=label)
    return lines + ([tables_line] if tables_line else [])


def _standby_aliases(profile: EnvProfile, from_cache: bool, data_ip: str, aliases: Sequence[Any],
                     node_names: Optional[Mapping[str, str]]) -> List[str]:
    """有备库时的「备节点 ↔ 实例别名」(standby_map,复制视图是建档时采的);备机上改出「本机节点名」。"""
    if profile.version_layer.role == "standby":
        line = standby_map.self_line(profile)
    else:
        line = standby_map.summary_line(profile.config_layer.replication, aliases, self_ip=data_ip,
                                        node_names=node_names, label=_recorded_label(profile, from_cache))
    return [line] if line else []


def format_login_summary(profile: EnvProfile, *, from_cache: bool = False, database: str = "",
                         data_ip: str = "", aliases: Sequence[Any] = (),
                         node_names: Optional[Mapping[str, str]] = None) -> str:
    """生成给登录输出用的精简环境档案摘要。database 是取数实际所在的业务库(未切到业务库时留空:大表一行不出);
    data_ip / aliases / node_names 是本次登录的实例 IP、部署时登记的实例别名、各别名档案里记下的节点名
    (api 模式,standby_map.alias_context 给;不给就不出「备节点 ↔ 实例别名」)。"""
    source_tag = "复用缓存（指纹未变）" if from_cache else "实时建档"
    lines = ["\n## 环境档案摘要（%s）\n" % source_tag]
    if profile.summary_line:
        lines.append(_instance_summary(profile))
    lines.extend(_standby_aliases(profile, from_cache, data_ip, aliases, node_names))
    privs = profile.version_layer.privs
    if privs.rolname:
        lines.append("- **账号权限**：%s" % privs.brief_label())
    exp = profile.expectations
    beh_parts: List[str] = []
    mb = parse_memory_mb(profile.param_layer.get("work_mem"), default_unit="kB")
    if mb is not None:
        if mb < 1.0:
            mem_txt = "%.0fKB" % (mb * 1024.0)
        elif mb == int(mb):
            mem_txt = "%.0fMB" % mb
        else:
            mem_txt = "%.2fMB" % mb
        qmem = profile.param_layer.get("query_mem")
        qnote = ("（受 query_mem=%s 联动限制）" % qmem) if (qmem and qmem not in ("0", "0kB", "0MB")) else ""
        scope = "当前连接" if connection_setting(profile.param_layer, "work_mem") else "库级配置"
        beh_parts.append("%s work_mem≈%s%s" % (scope, mem_txt, qnote))
    if exp.conn_queue_threshold is not None:
        beh_parts.append(_conn_limit_text(profile.param_layer, exp.conn_queue_threshold))
    if exp.like_prefix_btree_usable is not None:
        beh_parts.append(
            "前缀 LIKE 普通索引%s（lc_collate=%s）"
            % ("可用" if exp.like_prefix_btree_usable else "默认不可用", exp.lc_collate or "未知")
        )
    timeouts = sampled_timeouts(profile.param_layer)
    if timeouts:
        beh_parts.append(timeouts)
    if beh_parts:
        lines.append("- **行为预期**：%s" % "；".join(beh_parts))
    # v1.6.1:接入应用的连接画像(连接数、最早 / 最晚建立、空闲最久),来自 env.app_connections
    # 复用缓存时登录会重采(collector._refresh_app_connections);重采失败的原因在跳过项里
    refresh_failed = any(s.startswith(app_conns.SCRIPT + ":") for s in profile.monitor_layer.skipped_items)
    apps_line = app_conns.summary_line(profile.config_layer.apps, built_at=profile.built_at, from_cache=from_cache,
                                       live=profile.config_layer.apps_live, refresh_failed=refresh_failed,
                                       conn_limit=_client_conn_limit(profile.param_layer))
    if apps_line:
        lines.append(apps_line)
    lines.extend(_jobs_and_tables(profile, from_cache, database))
    if profile.monitor_layer.skipped_items:
        skipped = "、".join(profile.monitor_layer.skipped_items[:4])
        extra = "等 %d 项" % len(profile.monitor_layer.skipped_items) if len(profile.monitor_layer.skipped_items) > 4 else ""
        lines.append("- **跳过项**：%s%s（单项降级，不影响其余诊断）" % (skipped, extra))
    return "\n".join(lines) + "\n"
