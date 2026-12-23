"""白名单增量的顺序与各份内容(2026-11-19):部署自检据此告诉现场「从哪一份起、按顺序导完哪几份」。

为什么在这里有一份:docs/delivery/ 的增量文件只给中间件团队,不随技能装进技能目录,自检读不到。
这份是从那些文件解析出来的数据(新增了哪些脚本、更新了哪些、哪些改了执行库),守卫测试
agent/tests/test_grmp_deltas_units.py 逐份核对两边一致 —— 新出一份增量,这里要跟着补一行。

只按脚本名推断:缺的脚本最早由哪一份新增、执行库对不上的脚本最早由哪一份改过,就从那一份起导到最后一份。
只改正文的增量(名字都在)推断不出来。

**2026-11-30 起自检的建议改为「对齐到本版」**(advice):交付目录里的 scripts-align.sql(agent/tools/whitelist_align.py 生成)
第一部分按脚本名更新本版全部脚本、整段执行无害,第二部分只补缺的那几条 —— 不管现场在哪一版都能一次对齐,
不再按顺序导各份增量、也不再请现场导出白名单交给我方核对。plan() 留给发版台与排查用。
"""
from __future__ import annotations

from typing import Iterable, List, NamedTuple, Optional, Tuple

FULL = "scripts.sql"          # 首次导入用的全量
ALIGN = "scripts-align.sql"   # 对齐到本版:第一部分按名更新全部、第二部分只补缺的(agent/tools/whitelist_align.py)


class Delta(NamedTuple):
    file: str
    added: Tuple[str, ...]    # 这一份新增的脚本
    changed: Tuple[str, ...]  # 这一份更新的脚本(正文 / 参数 / 执行库)
    routing: Tuple[str, ...]  # 其中改了执行库(database_type 与 dbName)的


# 从旧到新;每一份都以前一份导完为前提
DELTAS: Tuple[Delta, ...] = (
    Delta("scripts-delta-20261018.sql",
          added=(
              "config.settings", "health.live_counters", "health.live_waits", "health.partitions",
              "health.snap_counters", "health.snap_waits", "health.storage", "health.sync_commit",
              "health.thread_pool", "health.wal_slots", "topsql.snap_statement", "vacuum.bloat_estimate",
              "vacuum.freeze_age",
          ),
          changed=(
              "proctune.plan_text_analyze", "sqltune.plan_text_analyze", "topsql.top_sql", "wdr.cache",
              "wdr.db_stat", "wdr.db_summary", "wdr.file_io", "wdr.snapshots", "wdr.top_sql",
          ),
          routing=()),
    Delta("scripts-delta-20261022.sql",
          added=(
              "explain.plan_from_history", "lockwait.asp_pairs", "lockwait.asp_sessions", "lockwait.asp_status",
              "wdr.plan_in_window",
          ),
          changed=(),
          routing=()),
    Delta("scripts-delta-20261024.sql",
          added=(),
          changed=(
              "health.conn_concentration", "health.conn_states", "health.long_xact", "health.overview",
              "health.stale_stats", "lockwait.asp_pairs", "lockwait.asp_sessions", "lockwait.asp_status",
              "memanalyze.gucs", "topsql.snap_statement", "topsql.top_sql", "vacuum.oldest_xmin",
          ),
          routing=()),
    Delta("scripts-delta-20261026.sql",
          added=(
              "sqltune.exec_history", "sqltune.stat_now", "sqltune.stat_trend",
          ),
          changed=(),
          routing=()),
    Delta("scripts-delta-20261030.sql",
          added=(
              "procinfo.source_adm", "proctune.source_adm",
          ),
          changed=(),
          routing=()),
    Delta("scripts-delta-20261105.sql",
          added=(
              "health.table_writes", "health.write_sessions", "health.write_sql", "health.xlog_by_session",
              "health.xlog_position", "vacuum.xid_lag", "vacuum.xmin_holder", "wdr.redo_io", "wdr.table_writes",
          ),
          changed=(
              "topsql.top_sql", "vacuum.dead_tuples",
          ),
          routing=()),
    Delta("scripts-delta-20261108.sql",
          added=(),
          changed=(
              "health.slow_sql", "health.storage", "slowsql.slow_sql", "topsql.top_sql",
          ),
          routing=()),
    Delta("scripts-delta-20261111.sql",
          added=(
              "login.current_db",
          ),
          changed=(
              "config.settings", "explain.active_pid", "explain.from_history", "explain.from_statement",
              "explain.kernel_funcs", "explain.multi_stmt_probe", "explain.plan_text",
              "explain.plan_text_analyze", "explain.plan_text_analyze_schema", "explain.plan_text_schema",
              "explain.relation_schemas", "explain.runtime_plan", "explain.runtime_plan_int4",
              "explain.session_by_pid", "health.invalid_index", "health.live_counters", "health.live_waits",
              "health.partitions", "health.snap_counters", "health.snap_waits", "health.stale_stats",
              "health.storage", "health.sync_commit", "health.table_writes", "health.thread_pool",
              "health.unused_index", "health.wal_slots", "health.write_sessions", "health.write_sql",
              "health.xlog_by_session", "health.xlog_position", "lockwait.pairs", "memanalyze.cols_bare",
              "memanalyze.cols_qualified", "procinfo.locate_schema", "procinfo.locate_search",
              "procinfo.proc_def", "procinfo.source_adm", "proctune.column_stats", "proctune.indexes",
              "proctune.locate_schema", "proctune.locate_search", "proctune.plan_text",
              "proctune.plan_text_analyze", "proctune.plan_text_analyze_schema", "proctune.plan_text_schema",
              "proctune.proc_def", "proctune.source_adm", "proctune.tables", "sqlreview.indexes",
              "sqlreview.tables", "sqltune.column_stats", "sqltune.column_types", "sqltune.indexes",
              "sqltune.plan_json", "sqltune.plan_json_schema", "sqltune.plan_text", "sqltune.plan_text_analyze",
              "sqltune.plan_text_analyze_schema", "sqltune.plan_text_schema", "sqltune.stats_freshness",
              "sqltune.tables", "topproc.top_procs", "topsql.snap_statement", "vacuum.bloat_estimate",
              "vacuum.dead_tuples", "vacuum.freeze_age", "vacuum.xid_lag", "vacuum.xmin_holder", "wdr.redo_io",
              "wdr.table_writes",
          ),
          routing=(
              "config.settings", "explain.active_pid", "explain.from_history", "explain.from_statement",
              "explain.kernel_funcs", "explain.multi_stmt_probe", "explain.plan_text",
              "explain.plan_text_analyze", "explain.plan_text_analyze_schema", "explain.plan_text_schema",
              "explain.relation_schemas", "explain.runtime_plan", "explain.runtime_plan_int4",
              "explain.session_by_pid", "health.invalid_index", "health.live_counters", "health.live_waits",
              "health.partitions", "health.snap_counters", "health.snap_waits", "health.stale_stats",
              "health.storage", "health.sync_commit", "health.table_writes", "health.thread_pool",
              "health.unused_index", "health.wal_slots", "health.write_sessions", "health.write_sql",
              "health.xlog_by_session", "health.xlog_position", "lockwait.pairs", "memanalyze.cols_bare",
              "memanalyze.cols_qualified", "procinfo.locate_schema", "procinfo.locate_search",
              "procinfo.proc_def", "procinfo.source_adm", "proctune.column_stats", "proctune.indexes",
              "proctune.locate_schema", "proctune.locate_search", "proctune.plan_text",
              "proctune.plan_text_analyze", "proctune.plan_text_analyze_schema", "proctune.plan_text_schema",
              "proctune.proc_def", "proctune.source_adm", "proctune.tables", "sqlreview.indexes",
              "sqlreview.tables", "sqltune.column_stats", "sqltune.column_types", "sqltune.indexes",
              "sqltune.plan_json", "sqltune.plan_json_schema", "sqltune.plan_text", "sqltune.plan_text_analyze",
              "sqltune.plan_text_analyze_schema", "sqltune.plan_text_schema", "sqltune.stats_freshness",
              "sqltune.tables", "topproc.top_procs", "topsql.snap_statement", "vacuum.bloat_estimate",
              "vacuum.dead_tuples", "vacuum.freeze_age", "vacuum.xid_lag", "vacuum.xmin_holder", "wdr.redo_io",
              "wdr.table_writes",
          )),
    Delta("scripts-delta-20261112.sql",
          added=(
              "memanalyze.sql_mem_history", "wdr.redo_io_live",
          ),
          changed=(),
          routing=()),
    Delta("scripts-delta-20261116.sql",
          added=(),
          changed=(
              "lockwait.pairs", "vacuum.dead_tuples",
          ),
          routing=()),
    Delta("scripts-delta-20261119.sql",
          added=(),
          changed=(
              "explain.kernel_funcs", "health.stale_stats", "health.unused_index", "lockwait.pairs",
          ),
          routing=()),
    Delta("scripts-delta-20261123.sql",
          added=(),
          changed=(
              "explain.kernel_funcs", "health.partitions", "health.stale_stats", "health.table_writes",
              "health.unused_index", "lockwait.pairs", "login.current_db", "procinfo.locate_search",
              "procinfo.proc_def", "proctune.locate_search", "proctune.proc_def", "sqlreview.indexes",
              "sqlreview.tables",
          ),
          routing=()),
    Delta("scripts-delta-20261125.sql",
          added=(
              "sqltune.plan_yaml",
          ),
          changed=(
              "explain.relation_schemas", "health.partitions", "health.table_writes", "health.unused_index",
              "procinfo.locate_schema", "procinfo.proc_def", "proctune.column_stats", "proctune.indexes",
              "proctune.locate_schema", "proctune.proc_def", "proctune.tables", "sqlreview.indexes",
              "sqlreview.tables", "sqltune.column_stats", "sqltune.column_types", "sqltune.indexes",
              "sqltune.stats_freshness", "sqltune.tables", "topproc.top_procs", "vacuum.bloat_estimate",
              "vacuum.dead_tuples",
          ),
          routing=()),
    # v1.5.5:时段锁回看改为只读落表 gs_asp 的三条新脚本(lockwait.asp_* 读 ASP 内存视图,生产禁查,本版不再使用、
    # 增量里只注释说明);复制槽保留位置无效时不再算出不可能的落后量;内存分析按会话拆上下文、SQL 排序 / 哈希统计
    Delta("scripts-delta-20261201.sql",
          added=(
              "lockwait.hist_pairs", "lockwait.hist_sessions", "lockwait.hist_status",
              "memanalyze.session_ctx_top", "memanalyze.sql_sort_hash",
          ),
          changed=(
              "health.wal_slots", "memanalyze.activity",
          ),
          routing=()),
    # v1.6.0:新增 20 条只读白名单(16 条 postgres + 4 条 appbusiness),覆盖账号权限、环境深挖、
    # 时段对比/计划漂移/风险量化、锁阻塞根线索、变更追溯与应急留证
    Delta("scripts-delta-20261204.sql",
          added=(
              "change.config_diff", "change.recent_ddl", "change.recent_stats",
              "diag.sql_baseline_compare", "diag.sql_plan_drift", "diag.table_impact",
              "diag.wdr_wait_series", "diag.xact_rollback_risk",
              "emergency.snapshot_capture",
              "env.app_connections", "env.fingerprint", "env.obs_coverage",
              "env.os_runtime", "env.scheduled_jobs", "env.top_tables",
              "env.version_probe", "env.wdr_coverage", "env.wdr_load_series",
              "lockwait.root_clues", "login.account_privs",
          ),
          changed=(
              "explain.plan_from_history", "topsql.snap_statement", "topsql.top_sql",
              "wdr.plan_in_window", "wdr.top_sql",
          ),
          routing=()),
    # v1.6.1:新增 4 条只读白名单(库级 / 用户级参数覆盖、按分钟按应用的活跃会话走势、备库侧接收与回放位置、
    # 冻结水位下钻到表与分区);env.top_tables 的候选集并入按实际总大小取的一批,env.app_connections 加连接时长
    # 与空闲时长,health.replication 加主库当前位置与发送 / 写入 / 落盘 / 回放 / 网络分段(后两条只加列)
    Delta("scripts-delta-20261208.sql",
          added=(
              "config.db_role_settings", "diag.asp_app_series", "health.standby_replay",
              "vacuum.table_freeze_age",
          ),
          changed=(
              "env.app_connections", "env.top_tables", "health.replication",
          ),
          routing=()),
    # v1.7.0:新增 4 条只读白名单(都在 postgres 执行):按分钟按等待事件 / 按语句的活跃会话走势(只读落表 gs_asp)、
    # 按分钟的语句历史走势、归档进度与「日志被强制回收」告警。巡检的起点定位与恢复能力检查用
    Delta("scripts-delta-20261211.sql",
          added=(
              "diag.asp_sql_series", "diag.asp_wait_series", "diag.stmt_hist_series", "health.archive_status",
          ),
          changed=(),
          routing=()),
    # v1.7.1:新增 20 条宽口径只读条目(registry/adhoc/,dynamic: true):每条一张系统视图 + 行数上限,由白名单取数技能
    # gaussdb-whitelist 按需调用、取回后在本地筛选汇总。可选导入:技能代码里没有它们的全名,部署自检不按「本版必需」报缺,
    # 只在「宽口径条目包」一项点名没导的几条(据这里说在哪份增量里新增)
    Delta("scripts-delta-20261216.sql",
          added=(
              "adhoc.activity", "adhoc.asp_window", "adhoc.bgwriter", "adhoc.database", "adhoc.db_conflicts",
              "adhoc.locks", "adhoc.prepared_xacts", "adhoc.repl_slots", "adhoc.replication", "adhoc.session_memory",
              "adhoc.settings", "adhoc.statio_tables", "adhoc.stmt_history_window", "adhoc.table_sizes",
              "adhoc.thread_wait", "adhoc.user_functions", "adhoc.user_indexes", "adhoc.user_tables",
              "adhoc.wlm_sessions", "adhoc.xact_tables",
          ),
          changed=(),
          routing=()),
    Delta("scripts-delta-20261222.sql", added=("health.hist_long_xact",), changed=(), routing=()),
)


def plan(missing: Iterable[str] = (), misrouted: Iterable[str] = ()) -> Optional[List[str]]:
    """从最早一份能解释缺口的增量起,到最新一份为止的文件名;推断不出来(有缺口不是任何一份增量带来的)返回 None。"""
    missing, misrouted = set(missing), set(misrouted)
    if not missing and not misrouted:
        return []
    starts = []
    for names, field in ((missing, "added"), (misrouted, "routing")):
        for n in names:
            hit = [i for i, d in enumerate(DELTAS) if n in getattr(d, field)]
            if not hit:
                return None
            starts.append(min(hit))
    return [d.file for d in DELTAS[min(starts):]]


def advice(missing: Iterable[str] = (), misrouted: Iterable[str] = ()) -> str:
    """给自检用的一句话:执行对齐 SQL 的第一部分,第二部分只补缺的那几条(点名)。没有缺口返回空串。"""
    missing, misrouted = sorted(set(missing)), sorted(set(misrouted))
    if not missing and not misrouted:
        return ""
    second = ("第二部分(补登记)只执行这 %d 条:%s" % (len(missing), "、".join(missing)) if missing
              else "第二部分不用执行")
    return ("请中间件团队执行本版交付目录里的 %s:第一部分(按脚本名更新)整段执行;%s。导完再跑一次部署自检。"
            "不用再按顺序导各份增量,也不用导出白名单核对" % (ALIGN, second))


__all__ = ["FULL", "ALIGN", "Delta", "DELTAS", "plan", "advice"]
