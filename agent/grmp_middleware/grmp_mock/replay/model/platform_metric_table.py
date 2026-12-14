"""TPOPS 监控指标常量表:分组、指标名、单位、采集周期(TPOPS-24.7.30.10 API 参考 §4.15.2「查询监控指标分组」与附录 A.4
「监控指标项」)。

单位:CPUMEMORY 一组照 §4.15.2 响应示例(% / Count / GB / MB);其余文档没写,按指标含义给(%、Count、Count/s、ms、
MB、MB/s、KB/s、s),联调拿到现场返回后在这里统一校正。采集周期:主机类 10 秒;库内会话、事务、锁、同步 60 秒;
内存与进程状态 300 秒(取一次要把全部会话的内存加一遍,平台侧也是低频采)。
附录里没写英文名的三项(CPU 5min / 15min 负载)不列;集中式实例没有 CN / GTM,对应指标返回空曲线。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Tuple


@dataclass(frozen=True)
class MetricDef:
    name: str
    group: str
    unit: str
    freq_s: int


_HOST, _DB, _SLOW = 10, 60, 300


def _g(group: str, freq: int, *items: Tuple[str, str]) -> Tuple[MetricDef, ...]:
    return tuple(MetricDef(name, group, unit, freq) for name, unit in items)


CPUMEMORY = _g("CPUMEMORY", _HOST, ("sys001_cpu_usage", "%"), ("cpu_sys_usage", "%"), ("cpu_user_usage", "%"),
               ("sys002_idle_usage", "%"), ("sys016_cpu_load", "Count"), ("cpu_wait_usage", "%")) + _g(
    "CPUMEMORY", _SLOW, ("sys010_mem_usage", "%"), ("mem_used_size", "GB"), ("buffer_size", "GB"), ("cache_size", "GB"),
    ("sys013_mem_free_size", "GB"), ("sys024_swap_total_size", "MB"), ("sys026_swap_used_size", "MB"),
    ("sys025_swap_used_ratio", "%"))
IOSTORAGE = _g("IOSTORAGE", _HOST, ("sys072_disk_read_throughput", "MB/s"), ("sys071_disk_write_throughput", "MB/s"),
               ("sys081_svctm", "ms"), ("sys069_iops", "Count/s"), ("sys075_avg_disk_ms_per_write", "ms"),
               ("sys076_avg_disk_ms_per_read", "ms")) + _g(
    "IOSTORAGE", _DB, ("sys064_disk_total_size", "GB"), ("sys063_disk_used_size", "GB"), ("sys065_disk_usage", "%"),
    ("nas_usage", "%"), ("sys014_signal_num", "Count"), ("rds122_gaussv5_fd_leak_num", "Count"),
    ("sys041_sys_disk_usage", "%"), ("sys023_file_handler_num", "%"))
NETWORK = _g("NETWORK", _HOST, ("sys011_bytes_in", "KB/s"), ("sys012_bytes_out", "KB/s"), ("rx_errors", "Count"),
             ("rx_dropped", "Count"), ("tx_errors", "Count"), ("tx_dropped", "Count"))
CONNECTION = _g("CONNECTION", _DB, ("rds081_gaussv5_login_counter", "Count/s"), ("rds082_gaussv5_logout_counter", "Count/s"),
                ("rds143_gaussv5_online_session", "Count"), ("rds117_gaussv5_active_session", "Count"),
                ("rds118_gaussv5_wait_session", "Count"), ("rds086_gaussv5_active_ratio", "%"),
                ("rds085_gaussv5_wait_ratio", "%"), ("rds195_gaussv5_locks_session", "Count"),
                ("rds196_gaussv5_locks_ratio", "%"), ("rds089_gaussv5_inuse_counter", "Count"),
                ("rds144_online_ratio", "%"))
TRANSACTION = _g("TRANSACTION", _DB, ("rds190_long_running_transaction_exectime", "s"),
                 ("rds092_gaussv5_commit_counter", "Count/s"), ("rds093_gaussv5_rollback_counter", "Count/s"),
                 ("rds400_gaussv5_total_counter", "Count/s"), ("rds401_gaussv5_commit_ratio", "%"),
                 ("rds097_gaussv5_rollback_ratio", "%"), ("rds402_gaussv5_ddl_dml_dcl_count", "Count/s"),
                 ("rds103_gaussv5_P80", "ms"), ("rds104_gaussv5_P95", "ms"), ("rds094_gaussv5_bg_commit_counter", "Count/s"),
                 ("rds095_gaussv5_bg_rollback_counter", "Count/s"), ("rds098_gaussv5_bg_rollback_ratio", "%"),
                 ("rds096_gaussv5_resp_avg", "ms"), ("rds099_gaussv5_ddl_count", "Count/s"),
                 ("rds100_gaussv5_dml_count", "Count/s"), ("rds101_gaussv5_dcl_count", "Count/s"),
                 ("rds102_gaussv5_ddl_dcl_ratio", "%"), ("rds403_gaussv5_insert_sql_count", "Count/s"),
                 ("rds405_gaussv5_delete_sql_count", "Count/s"), ("rds406_gaussv5_update_sql_count", "Count/s"),
                 ("rds404_gaussv5_select_sql_count", "Count/s"), ("rds129_select_distribution", "%"),
                 ("rds130_update_distribution", "%"), ("rds131_insert_distribution", "%"),
                 ("rds132_delete_distribution", "%"), ("rds145_gaussdbv5_statement", "Count"))
LOCK = _g("LOCK", _DB, ("rds091_gaussv5_deadlocks", "Count"), ("rds408_gaussv5_relation_locks_count", "Count"),
          ("rds409_gaussv5_tuple_locks_count", "Count"), ("rds410_gaussv5_other_locks_count", "Count"),
          ("rds407_gaussv5_total_locks_count", "Count"))
SYNCSTAT = _g("SYNCSTAT", _DB, ("rds079_gaussv5_current_sleep_time", "us"), ("rds080_gaussv5_current_rto", "s"),
              ("rds083_gaussv5_standby_delay", "MB"), ("rds105_gaussv5_ckpt_delay", "MB"), ("rds125_dirty_page_num", "Count"),
              ("rds124_candidate_slots_num", "Count"), ("rds192_replication_slot_wal_log_size", "MB"),
              ("rds123_xlog_lsn", "MB/s"))
PROCESSRESOURCE = _g("PROCESSRESOURCE", _DB, ("rds108_gaussdbv5_thread_pool", "%"), ("rds126_xlog_num", "Count"),
                     ("rds106_gaussv5_phyrds", "Count/s"), ("rds107_gaussv5_phywrts", "Count/s"),
                     ("rds411_gaussv5_blks_read_counter", "Count/s"), ("rds412_gaussv5_blks_hit_counter", "Count/s"),
                     ("rds090_gaussv5_buffer_hit_ratio", "%"), ("rds127_sys_database_size", "MB"),
                     ("rds128_user_database_size", "MB"), ("rds184_bad_block_num", "Count"), ("rds170_undo_size", "Count"),
                     ("rds171_undo_rate", "Count/s")) + _g(
    "PROCESSRESOURCE", _SLOW, ("rds112_max_dynamic_memory", "MB"), ("rds113_dynamic_used_memory", "MB"),
    ("rds114_dynamic_used_memory_usage", "%"), ("rds116_shared_used_memory", "MB"), ("rds109_max_process_memory", "MB"),
    ("rds110_process_used_memory", "MB"), ("rds111_process_used_memory_usage", "%"), ("rds115_other_used_memory", "MB"))
INSTATUS = _g("INSTATUS", _DB, ("gaussdb_instance_status", "Count"), ("datanode_switch_status", "Count")) + _g(
    "INSTATUS", _SLOW, ("rds133_cn_startup_time", "s"), ("rds134_dn_startup_time", "s"), ("rds135_gtm_startup_time", "s"),
    ("rds136_cms_startup_time", "s"), ("rds137_etcd_startup_time", "s"), ("rds138_cma_startup_time", "s"),
    ("rds139_gtm_process_mem_usage", "MB"), ("rds140_etcd_process_mem_usage", "MB"),
    ("rds141_cms_process_mem_usage", "MB"), ("rds142_cma_process_mem_usage", "MB"), ("rds119_cn_temp_dir_size", "MB"),
    ("rds120_dn_temp_dir_size", "MB"), ("rds121_etcd_data_dir_size", "MB"), ("rds148_gaussdbv5_error_om", "Count"),
    ("rds149_gaussdbv5_error_cm", "Count"), ("rds150_gaussdbv5_error_kernel", "Count"),
    ("rds150_om_agent_process", "Count"), ("rds151_om_monitor_process", "Count"))
AGENTSTATUS = _g("AGENTSTATUS", _DB, ("rds075_dbmanager_process_code", "Count"), ("rds076_watchdog_process_code", "Count"),
                 ("rds077_agentmonitor_process_code", "Count"))
FORDR = _g("FORDR", _DB, ("rds172_streaming_dr_xlog_gap", "MB"), ("rds175_streaming_dr_xlog_replay_rate", "MB/s"),
           ("rds173_streaming_dr_xlog_to_be_replayed", "MB"), ("rds174_streaming_dr_xlog_flushing_rate", "MB/s"),
           ("rds176_streaming_dr_rpo", "s"), ("rds177_streaming_dr_rto", "s"))

GROUP_ORDER = ("CPUMEMORY", "CONNECTION", "SYNCSTAT", "PROCESSRESOURCE", "NETWORK", "TRANSACTION", "IOSTORAGE", "LOCK",
               "INSTATUS", "FORDR", "AGENTSTATUS")
_ALL = CPUMEMORY + IOSTORAGE + NETWORK + CONNECTION + TRANSACTION + LOCK + SYNCSTAT + PROCESSRESOURCE + INSTATUS + \
    AGENTSTATUS + FORDR
METRICS: Dict[str, MetricDef] = {m.name: m for m in _ALL}
BY_GROUP: Dict[str, Tuple[MetricDef, ...]] = {g: tuple(m for m in _ALL if m.group == g) for g in GROUP_ORDER}

# 剧本里告警的 metric 写法(短名)→ 平台指标名;直接写平台指标名也认
ALIASES: Dict[str, str] = {
    "cpu_usage": "sys001_cpu_usage", "host_cpu_usage": "sys001_cpu_usage", "mem_usage": "sys010_mem_usage",
    "disk_usage": "sys065_disk_usage", "connections": "rds143_gaussv5_online_session",
    "online_sessions": "rds143_gaussv5_online_session", "connection_usage": "rds144_online_ratio",
    "active_sessions": "rds117_gaussv5_active_session", "wait_sessions": "rds118_gaussv5_wait_session",
    "lock_sessions": "rds195_gaussv5_locks_session", "tps": "rds400_gaussv5_total_counter",
    "qps": "rds402_gaussv5_ddl_dml_dcl_count", "dynamic_memory_usage": "rds114_dynamic_used_memory_usage",
    "standby_delay": "rds083_gaussv5_standby_delay", "long_transaction": "rds190_long_running_transaction_exectime",
    "resp_avg": "rds096_gaussv5_resp_avg", "disk_read": "sys072_disk_read_throughput",
}


def resolve(name: str) -> str:
    """剧本 / 请求里的指标写法 → 平台指标名;认不出返回空串。"""
    real = ALIASES.get(name, name)
    return real if real in METRICS else ""
