"""平台监控里的数据库类指标(连接、事务、锁、同步、进程资源、实例状态、Agent、容灾):与库内同源。

  会话类:在线 / 活跃 / 等待 / 等锁会话、最长事务取 platform_sessions(与 pg_stat_activity、锁视图同一批会话);
  事务类:每秒提交 = 库级提交累计(st.db_cum("commits"),与 pg_stat_database 同源)在一个采集周期里的增量 ÷ 周期;
          回滚取实例的回滚计数器(备库没有业务事务,为 0);TPS = 提交 + 回滚;各类语句每秒次数按 SQL 的 kind 汇总负载速率;
          平均响应 = 各 SQL 单次耗时按速率加权;P80 / P95 按平均值的固定倍数给;
  同步类:备节点的主备延迟 = 主库位置 − 备库已回放位置(health.replication 同源,断开时停在断开那一刻);主节点给 0;
          复制槽保留量取 platform_disk 的登记(库内 replication.slots / replication_slots,与 health.wal_slots 同源);
  进程资源:动态内存、进程内存与 memanalyze 同源;库大小与 health.storage 同源;
  实例状态:1 正常 / 0 异常(主机 abnormal 时节点在线但 DN 异常);集中式实例没有 CN / GTM,对应指标无数据;
  容灾类:没有 platform.dr 时无数据。
"""
from __future__ import annotations

import math
from typing import Callable, Dict, Optional

from .. import noise
from . import health_repl, platform_disk, platform_sessions
from .platform_host_metrics import Ctx, dynamic_used_mb, mem_param, process_used_mb
from .platform_nodes import memo, spec

MB = 1024.0 * 1024.0
P80_FACTOR, P95_FACTOR = 1.35, 2.6
KINDS_DML = ("select", "insert", "update", "delete")
ERROR_FREE = 0.0
STARTUP_LAG_S = {"cms": 25.0, "etcd": 12.0, "cma": 30.0}
PROC_MEM_MB = {"etcd": 182.0, "cms": 96.0, "cma": 141.0}
TEMP_DIR_MB = 64.0
ETCD_DIR_MB = 238.0


def _span(c: Ctx) -> float:
    return max(1.0, c.freq)


def _db_cum(c: Ctx, key: str, x: float) -> float:
    """库级累计计数器(pg_stat_database 同源)在 x 的值;同一计数器被几个指标与相邻采样点共用,按世界缓存。"""
    return memo(c.st.model, ("plat-cum", c.st.inst.name, key, x), lambda: c.st.db_cum(key, None, x))


def _per_s(c: Ctx, cum: Callable[[float], float]) -> float:
    span = _span(c)
    return max(0.0, (cum(c.x) - cum(c.x - span)) / span)


def commits_per_s(c: Ctx) -> float:
    return _per_s(c, lambda x: _db_cum(c, "commits", x))


def rollbacks_per_s(c: Ctx) -> float:
    if c.node.is_standby:
        return 0.0
    return _per_s(c, lambda x: c.st.im.rollback.value(x))


def tps(c: Ctx) -> float:
    return commits_per_s(c) + rollbacks_per_s(c)


def _kind_rate(c: Ctx, *kinds: str) -> float:
    return sum(s.rate(c.x) for s in c.st.sqls if s.kind in kinds)


def _ratio(part: float, whole: float, empty: float = 0.0) -> float:
    return part / whole * 100.0 if whole > 0 else empty


def resp_avg_ms(c: Ctx) -> float:
    calls = sum(s.rate(c.x) for s in c.st.sqls)
    total = sum(s.rate(c.x) * s.per_call(c.x, "ms") for s in c.st.sqls)
    return total / calls if calls > 0 else 0.0


def online(c: Ctx) -> float:
    return float(platform_sessions.online(c.st, c.x))


def active(c: Ctx) -> float:
    return float(platform_sessions.active_counts(c.st, c.x)[0])


def waiting(c: Ctx) -> float:
    return float(platform_sessions.active_counts(c.st, c.x)[1])


def lock_waiting(c: Ctx) -> float:
    return float(platform_sessions.lock_counts(c.st, c.x)["waiting"])


def _max_conn(c: Ctx) -> float:
    raw = c.st.model.identity.param("max_connections", c.x, "1000", c.st.inst.name)
    try:
        return max(1.0, float(raw))
    except ValueError:
        return 1000.0


def _logins(c: Ctx, sign: float) -> float:
    span = _span(c)
    delta = platform_sessions.online(c.st, c.x) - platform_sessions.online(c.st, c.x - span)
    churn = noise.jitter(0.05, 0.4, "plat-login", c.st.inst.name, math.floor(c.x / span))
    return churn + max(0.0, sign * delta) / span


def standby_delay_mb(c: Ctx) -> float:
    if not c.node.is_standby:
        return 0.0
    primary = c.st.model.instances[c.st.model.doc.primary().name]
    pos = health_repl.positions(primary, health_repl.standby_spec(c.st.model.doc, c.node.name), c.x)
    return max(0.0, pos.primary - pos.replay) / MB


def current_rto_s(c: Ctx) -> float:
    rate = max(1.0, c.st.im.wal.rate.value(c.x))
    return standby_delay_mb(c) * MB / rate if c.node.is_standby else 0.0


def _db_size_mb(c: Ctx, user: bool) -> float:
    total = platform_disk.db_files_bytes(c.st, c.x)
    business = platform_disk.user_db_bytes(c.st, c.x)
    return (business if user else total - business) / MB


def _blks_per_s(c: Ctx, key: str) -> float:
    return _per_s(c, lambda x: _db_cum(c, key, x))


def _hit_ratio(c: Ctx) -> float:
    hit, read = _blks_per_s(c, "blks_hit"), _blks_per_s(c, "blks_read")
    return _ratio(hit, hit + read, 100.0)


def _uptime(c: Ctx, lag: float = 0.0) -> float:
    return max(0.0, c.x - c.st.instance_start + lag)


def _status(c: Ctx) -> float:
    return 1.0 if c.node.healthy else 0.0


def _const(value: float) -> Callable[[Ctx], float]:
    return lambda c: value


def _none(c: Ctx) -> Optional[float]:
    return None


def _dr(fn: Callable[[Ctx], float]) -> Callable[[Ctx], Optional[float]]:
    """容灾类:世界有跨区域容灾(platform.dr)且本节点是容灾链路的源节点才有数据。"""
    def run(c: Ctx) -> Optional[float]:
        dr = spec(c.st).dr
        return fn(c) if dr is not None and dr.link == c.node.name else None
    return run


def _dr_gap_mb(c: Ctx) -> float:
    return noise.jitter(1.6, 0.5, "plat-dr-gap", math.floor(c.x / 60.0))


DB_FNS: Dict[str, Callable[[Ctx], Optional[float]]] = {
    # CONNECTION
    "rds081_gaussv5_login_counter": lambda c: _logins(c, 1.0),
    "rds082_gaussv5_logout_counter": lambda c: _logins(c, -1.0),
    "rds143_gaussv5_online_session": online,
    "rds117_gaussv5_active_session": active,
    "rds118_gaussv5_wait_session": waiting,
    "rds086_gaussv5_active_ratio": lambda c: _ratio(active(c), online(c)),
    "rds085_gaussv5_wait_ratio": lambda c: _ratio(waiting(c), online(c)),
    "rds195_gaussv5_locks_session": lock_waiting,
    "rds196_gaussv5_locks_ratio": lambda c: _ratio(lock_waiting(c), online(c)),
    "rds089_gaussv5_inuse_counter": online,
    "rds144_online_ratio": lambda c: _ratio(online(c), _max_conn(c)),
    # TRANSACTION
    "rds190_long_running_transaction_exectime": lambda c: platform_sessions.longest_xact_s(c.st, c.x),
    "rds092_gaussv5_commit_counter": commits_per_s,
    "rds093_gaussv5_rollback_counter": rollbacks_per_s,
    "rds400_gaussv5_total_counter": tps,
    "rds401_gaussv5_commit_ratio": lambda c: _ratio(commits_per_s(c), tps(c), 100.0),
    "rds097_gaussv5_rollback_ratio": lambda c: _ratio(rollbacks_per_s(c), tps(c)),
    "rds402_gaussv5_ddl_dml_dcl_count": lambda c: _kind_rate(c, "ddl", *KINDS_DML),
    "rds103_gaussv5_P80": lambda c: resp_avg_ms(c) * P80_FACTOR,
    "rds104_gaussv5_P95": lambda c: resp_avg_ms(c) * P95_FACTOR,
    "rds094_gaussv5_bg_commit_counter": _const(0.0),
    "rds095_gaussv5_bg_rollback_counter": _const(0.0),
    "rds098_gaussv5_bg_rollback_ratio": _const(0.0),
    "rds096_gaussv5_resp_avg": resp_avg_ms,
    "rds099_gaussv5_ddl_count": lambda c: _kind_rate(c, "ddl"),
    "rds100_gaussv5_dml_count": lambda c: _kind_rate(c, *KINDS_DML),
    "rds101_gaussv5_dcl_count": _const(0.0),
    "rds102_gaussv5_ddl_dcl_ratio": lambda c: _ratio(_kind_rate(c, "ddl"), _kind_rate(c, "ddl", *KINDS_DML)),
    "rds403_gaussv5_insert_sql_count": lambda c: _kind_rate(c, "insert"),
    "rds405_gaussv5_delete_sql_count": lambda c: _kind_rate(c, "delete"),
    "rds406_gaussv5_update_sql_count": lambda c: _kind_rate(c, "update"),
    "rds404_gaussv5_select_sql_count": lambda c: _kind_rate(c, "select"),
    "rds129_select_distribution": lambda c: _ratio(_kind_rate(c, "select"), _kind_rate(c, *KINDS_DML)),
    "rds130_update_distribution": lambda c: _ratio(_kind_rate(c, "update"), _kind_rate(c, *KINDS_DML)),
    "rds131_insert_distribution": lambda c: _ratio(_kind_rate(c, "insert"), _kind_rate(c, *KINDS_DML)),
    "rds132_delete_distribution": lambda c: _ratio(_kind_rate(c, "delete"), _kind_rate(c, *KINDS_DML)),
    "rds145_gaussdbv5_statement": active,
    # LOCK
    "rds091_gaussv5_deadlocks": lambda c: 0.0 if c.node.is_standby else
    max(0.0, c.st.im.deadlocks.value(c.x) - c.st.im.deadlocks.value(c.x - _span(c))),
    "rds408_gaussv5_relation_locks_count": lambda c: float(platform_sessions.lock_counts(c.st, c.x)["relation"]),
    "rds409_gaussv5_tuple_locks_count": lambda c: float(platform_sessions.lock_counts(c.st, c.x)["tuple"]),
    "rds410_gaussv5_other_locks_count": lambda c: float(platform_sessions.lock_counts(c.st, c.x)["other"]),
    "rds407_gaussv5_total_locks_count": lambda c: float(platform_sessions.lock_counts(c.st, c.x)["total"]),
    # SYNCSTAT
    "rds079_gaussv5_current_sleep_time": _const(0.0),
    "rds080_gaussv5_current_rto": current_rto_s,
    "rds083_gaussv5_standby_delay": standby_delay_mb,
    "rds105_gaussv5_ckpt_delay": lambda c: noise.jitter(48.0, 0.3, "plat-ckpt", c.st.inst.name, math.floor(c.x / 60)),
    "rds125_dirty_page_num": lambda c: float(int(noise.jitter(41000, 0.3, "plat-dirty", c.st.inst.name,
                                                               math.floor(c.x / 60)))),
    "rds124_candidate_slots_num": lambda c: float(int(noise.jitter(520000, 0.05, "plat-cand", c.st.inst.name,
                                                                    math.floor(c.x / 60)))),
    "rds192_replication_slot_wal_log_size": lambda c: platform_disk.slot_retained_bytes(c.st, c.x) / MB,
    "rds123_xlog_lsn": lambda c: max(0.0, c.st.im.wal.rate.value(c.x)) / MB,
    # PROCESSRESOURCE
    "rds108_gaussdbv5_thread_pool": _const(0.0),
    "rds126_xlog_num": lambda c: float(platform_disk.wal_segments(c.st, c.x)),
    "rds106_gaussv5_phyrds": lambda c: _blks_per_s(c, "blks_read"),
    "rds107_gaussv5_phywrts": lambda c: max(0.0, c.st.im.wal.rate.value(c.x)) / 8192.0,
    "rds411_gaussv5_blks_read_counter": lambda c: _blks_per_s(c, "blks_read"),
    "rds412_gaussv5_blks_hit_counter": lambda c: _blks_per_s(c, "blks_hit"),
    "rds090_gaussv5_buffer_hit_ratio": _hit_ratio,
    "rds127_sys_database_size": lambda c: _db_size_mb(c, False),
    "rds128_user_database_size": lambda c: _db_size_mb(c, True),
    "rds184_bad_block_num": _const(0.0),
    "rds170_undo_size": _const(0.0),
    "rds171_undo_rate": _const(0.0),
    "rds112_max_dynamic_memory": lambda c: mem_param(c, "max_dynamic_mb"),
    "rds113_dynamic_used_memory": dynamic_used_mb,
    "rds114_dynamic_used_memory_usage": lambda c: _ratio(dynamic_used_mb(c), mem_param(c, "max_dynamic_mb")),
    "rds116_shared_used_memory": lambda c: mem_param(c, "shared_used_mb"),
    "rds109_max_process_memory": lambda c: mem_param(c, "max_process_mb"),
    "rds110_process_used_memory": process_used_mb,
    "rds111_process_used_memory_usage": lambda c: _ratio(process_used_mb(c), mem_param(c, "max_process_mb")),
    "rds115_other_used_memory": lambda c: mem_param(c, "other_used_mb"),
    # INSTATUS
    "gaussdb_instance_status": _status,
    "datanode_switch_status": _const(0.0),
    "rds133_cn_startup_time": _none,
    "rds134_dn_startup_time": _uptime,
    "rds135_gtm_startup_time": _none,
    "rds136_cms_startup_time": lambda c: _uptime(c, STARTUP_LAG_S["cms"]),
    "rds137_etcd_startup_time": lambda c: _uptime(c, STARTUP_LAG_S["etcd"]),
    "rds138_cma_startup_time": lambda c: _uptime(c, STARTUP_LAG_S["cma"]),
    "rds139_gtm_process_mem_usage": _none,
    "rds140_etcd_process_mem_usage": lambda c: noise.jitter(PROC_MEM_MB["etcd"], 0.05, "plat-pm", "etcd", c.st.inst.name),
    "rds141_cms_process_mem_usage": lambda c: noise.jitter(PROC_MEM_MB["cms"], 0.05, "plat-pm", "cms", c.st.inst.name),
    "rds142_cma_process_mem_usage": lambda c: noise.jitter(PROC_MEM_MB["cma"], 0.05, "plat-pm", "cma", c.st.inst.name),
    "rds119_cn_temp_dir_size": _none,
    "rds120_dn_temp_dir_size": _const(TEMP_DIR_MB),
    "rds121_etcd_data_dir_size": _const(ETCD_DIR_MB),
    "rds148_gaussdbv5_error_om": _const(ERROR_FREE),
    "rds149_gaussdbv5_error_cm": _const(ERROR_FREE),
    "rds150_gaussdbv5_error_kernel": _const(ERROR_FREE),
    "rds150_om_agent_process": _const(1.0),
    "rds151_om_monitor_process": _const(1.0),
    # AGENTSTATUS(0 = 进程正常)
    "rds075_dbmanager_process_code": _const(0.0),
    "rds076_watchdog_process_code": _const(0.0),
    "rds077_agentmonitor_process_code": _const(0.0),
    # FORDR
    "rds172_streaming_dr_xlog_gap": _dr(_dr_gap_mb),
    "rds175_streaming_dr_xlog_replay_rate": _dr(lambda c: max(0.0, c.st.im.wal.rate.value(c.x)) / MB),
    "rds173_streaming_dr_xlog_to_be_replayed": _dr(lambda c: _dr_gap_mb(c) * 0.4),
    "rds174_streaming_dr_xlog_flushing_rate": _dr(lambda c: max(0.0, c.st.im.wal.rate.value(c.x)) / MB),
    "rds176_streaming_dr_rpo": _dr(lambda c: _dr_gap_mb(c) * MB / max(1.0, c.st.im.wal.rate.value(c.x))),
    "rds177_streaming_dr_rto": _dr(lambda c: noise.jitter(18.0, 0.3, "plat-dr-rto", math.floor(c.x / 60.0))),
}
