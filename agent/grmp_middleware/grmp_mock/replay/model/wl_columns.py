"""白名单通用回答(v1.7.1)用到的系统视图列定义:列名与取值类别,按 openGauss 5.0.3 实测(pg_attribute)抄录。

类别:int(整数类 / oid / xid)、float(double precision)、bool、ts(timestamptz)、text(其余,含 name / inet / 数组)。
pg_database 另带 GaussDB 现场报文里有的 dattimezone、dattype 与隐藏列 oid(health.db_info 与这里同一组列)。
pg_class / pg_namespace 只列「按表汇总空间」用得到的几列;pg_query_audit 是集合返回函数,列是它的 OUT 参数。
pg_stats、pg_proc、pg_job、pg_job_proc 按 GaussDB 数据字典;snapshot.snapshot、snapshot.snap_global_config_settings
按 openGauss WDR 快照表(后者是 pg_settings 的列加 snap_ 前缀,再加快照号与节点名)。
"""
from __future__ import annotations

from typing import Dict, Tuple

_SPEC = {
    "gs_asp": "sampleid:int sample_time:ts need_flush_sample:bool databaseid:int thread_id:int sessionid:int "
              "start_time:ts event lwtid:int psessionid:int tlevel:int smpid:int userid:int application_name "
              "client_addr client_hostname client_port:int query_id:int unique_query_id:int user_id:int cn_id:int "
              "unique_query locktag lockmode block_sessionid:int wait_status global_sessionid xact_start_time:ts "
              "query_start_time:ts state",
    "gs_session_memory_detail": "sessid sesstype contextname level:int parent totalsize:int freesize:int usedsize:int",
    "gs_wlm_session_statistics": "datid:int dbname schemaname nodename username application_name client_addr "
                                 "client_hostname client_port:int query_band pid:int sessionid:int block_time:int "
                                 "start_time:ts duration:int estimate_total_time:int estimate_left_time:int enqueue "
                                 "resource_pool control_group estimate_memory:int min_peak_memory:int "
                                 "max_peak_memory:int average_peak_memory:int memory_skew_percent:int spill_info "
                                 "min_spill_size:int max_spill_size:int average_spill_size:int spill_skew_percent:int "
                                 "min_dn_time:int max_dn_time:int average_dn_time:int dntime_skew_percent:int "
                                 "min_cpu_time:int max_cpu_time:int total_cpu_time:int cpu_skew_percent:int "
                                 "min_peak_iops:int max_peak_iops:int average_peak_iops:int iops_skew_percent:int "
                                 "warning queryid:int query query_plan node_group top_cpu_dn top_mem_dn",
    "pg_database": "oid:int datname datdba:int encoding:int datcollate datctype datistemplate:bool datallowconn:bool "
                   "datconnlimit:int datlastsysoid:int datfrozenxid:int dattablespace:int datcompatibility datacl "
                   "datfrozenxid64:int datminmxid:int dattimezone dattype",
    "pg_locks": "locktype database:int relation:int page:int tuple:int bucket:int virtualxid transactionid:int "
                "classid:int objid:int objsubid:int virtualtransaction pid:int sessionid:int mode granted:bool "
                "fastpath:bool locktag global_sessionid",
    "pg_prepared_xacts": "transaction:int gid prepared:ts owner database",
    "pg_replication_slots": "slot_name plugin slot_type datoid:int database active:bool xmin:int catalog_xmin:int "
                            "restart_lsn dummy_standby:bool confirmed_flush",
    "pg_roles": "rolname rolsuper:bool rolinherit:bool rolcreaterole:bool rolcreatedb:bool rolcatupdate:bool "
                "rolcanlogin:bool rolreplication:bool rolauditadmin:bool rolsystemadmin:bool rolconnlimit:int "
                "rolpassword rolvalidbegin:ts rolvaliduntil:ts rolrespool rolparentid:int roltabspace rolconfig oid:int "
                "roluseft:bool rolkind nodegroup roltempspace rolspillspace rolmonitoradmin:bool "
                "roloperatoradmin:bool rolpolicyadmin:bool",
    "pg_settings": "name setting unit category short_desc extra_desc context vartype source min_val max_val enumvals "
                   "boot_val reset_val sourcefile sourceline:int",
    "pg_stat_activity": "datid:int datname pid:int sessionid:int usesysid:int usename application_name client_addr "
                        "client_hostname client_port:int backend_start:ts xact_start:ts query_start:ts "
                        "state_change:ts waiting:bool enqueue state resource_pool query_id:int query connection_info "
                        "unique_sql_id:int trace_id",
    "pg_stat_bgwriter": "checkpoints_timed:int checkpoints_req:int checkpoint_write_time:float "
                        "checkpoint_sync_time:float buffers_checkpoint:int buffers_clean:int maxwritten_clean:int "
                        "buffers_backend:int buffers_backend_fsync:int buffers_alloc:int stats_reset:ts",
    "pg_stat_database": "datid:int datname numbackends:int xact_commit:int xact_rollback:int blks_read:int "
                        "blks_hit:int tup_returned:int tup_fetched:int tup_inserted:int tup_updated:int "
                        "tup_deleted:int conflicts:int temp_files:int temp_bytes:int deadlocks:int "
                        "blk_read_time:float blk_write_time:float stats_reset:ts",
    "pg_stat_database_conflicts": "datid:int datname confl_tablespace:int confl_lock:int confl_snapshot:int "
                                  "confl_bufferpin:int confl_deadlock:int",
    "pg_stat_replication": "pid:int usesysid:int usename application_name client_addr client_hostname "
                           "client_port:int backend_start:ts state sender_sent_location receiver_write_location "
                           "receiver_flush_location receiver_replay_location sync_priority:int sync_state",
    "pg_stat_user_functions": "funcid:int schemaname funcname calls:int total_time:float self_time:float",
    "pg_stat_user_indexes": "relid:int indexrelid:int schemaname relname indexrelname idx_scan:int "
                            "idx_tup_read:int idx_tup_fetch:int",
    "pg_stat_user_tables": "relid:int schemaname relname seq_scan:int seq_tup_read:int idx_scan:int "
                           "idx_tup_fetch:int n_tup_ins:int n_tup_upd:int n_tup_del:int n_tup_hot_upd:int "
                           "n_live_tup:int n_dead_tup:int last_vacuum:ts last_autovacuum:ts last_analyze:ts "
                           "last_autoanalyze:ts vacuum_count:int autovacuum_count:int analyze_count:int "
                           "autoanalyze_count:int last_data_changed:ts",
    "pg_stat_xact_user_tables": "relid:int schemaname relname seq_scan:int seq_tup_read:int idx_scan:int "
                                "idx_tup_fetch:int n_tup_ins:int n_tup_upd:int n_tup_del:int n_tup_hot_upd:int",
    "pg_statio_user_tables": "relid:int schemaname relname heap_blks_read:int heap_blks_hit:int idx_blks_read:int "
                             "idx_blks_hit:int toast_blks_read:int toast_blks_hit:int tidx_blks_read:int "
                             "tidx_blks_hit:int",
    "pg_thread_wait_status": "node_name db_name thread_name query_id:int tid:int sessionid:int lwtid:int "
                             "psessionid:int tlevel:int smpid:int wait_status wait_event locktag lockmode "
                             "block_sessionid:int global_sessionid",
    "statement_history": "db_name schema_name origin_node:int user_name application_name client_addr "
                         "client_port:int unique_query_id:int debug_query_id:int query start_time:ts finish_time:ts "
                         "slow_sql_threshold:int transaction_id:int thread_id:int session_id:int n_soft_parse:int "
                         "n_hard_parse:int query_plan n_returned_rows:int n_tuples_fetched:int n_tuples_returned:int "
                         "n_tuples_inserted:int n_tuples_updated:int n_tuples_deleted:int n_blocks_fetched:int "
                         "n_blocks_hit:int db_time:int cpu_time:int execution_time:int parse_time:int plan_time:int "
                         "rewrite_time:int pl_execution_time:int pl_compilation_time:int data_io_time:int "
                         "net_send_info net_recv_info net_stream_send_info net_stream_recv_info lock_count:int "
                         "lock_time:int lock_wait_count:int lock_wait_time:int lock_max_count:int lwlock_count:int "
                         "lwlock_wait_count:int lwlock_time:int lwlock_wait_time:int details is_slow_sql:bool "
                         "trace_id advise",
    "pg_class": "oid:int relname relnamespace:int relkind reltuples:float relpages:int relowner:int",
    "pg_namespace": "oid:int nspname nspowner:int",
    "pg_query_audit": "time:ts type result userid username database client_conninfo object_name detail_info "
                      "node_name thread_id local_port remote_port",
    "pg_stats": "schemaname tablename attname inherited:bool null_frac:float avg_width:int n_distinct:float "
                "n_dndistinct:float most_common_vals most_common_freqs histogram_bounds correlation:float "
                "most_common_elems most_common_elem_freqs elem_count_histogram",
    "pg_proc": "oid:int proname pronamespace:int proowner:int prolang:int procost:float prorows:float "
               "provariadic:int protransform proisagg:bool proiswindow:bool prosecdef:bool proleakproof:bool "
               "proisstrict:bool proretset:bool provolatile pronargs:int pronargdefaults:int prorettype:int "
               "proargtypes proallargtypes proargmodes proargnames proargdefaults prosrc probin proconfig proacl "
               "prodefaultargpos fencedmode:bool proshippable:bool propackage:bool prokind proargsrc "
               "propackageid:int proisprivate:bool proargtypesext prodefaultargposext allargtypes allargtypesext",
    "pg_job": "job_id:int current_postgres_pid:int log_user priv_user dbname node_name job_status start_date:ts "
              "next_run_date:ts failure_count:int interval last_start_date:ts last_end_date:ts last_suc_date:ts "
              "this_run_date:ts nspname job_name end_date:ts enable:bool failure_msg",
    "pg_job_proc": "job_id:int what job_name",
    "snapshot": "snapshot_id:int start_ts:ts end_ts:ts",
    "snap_global_config_settings": "snapshot_id:int snap_node_name snap_name snap_setting snap_unit snap_category "
                                   "snap_short_desc snap_extra_desc snap_context snap_vartype snap_source "
                                   "snap_min_val snap_max_val snap_enumvals snap_boot_val snap_reset_val "
                                   "snap_sourcefile snap_sourceline:int",
}


def _parse(spec: str) -> Tuple[Tuple[str, str], ...]:
    out = []
    for item in spec.split():
        name, _, kind = item.partition(":")
        out.append((name, kind or "text"))
    return tuple(out)


COLUMNS: Dict[str, Tuple[Tuple[str, str], ...]] = {view: _parse(spec) for view, spec in _SPEC.items()}


def names(view: str) -> Tuple[str, ...]:
    return tuple(n for n, _ in COLUMNS[view])


def kinds(view: str) -> Dict[str, str]:
    return dict(COLUMNS[view])


# 各视图里时间列、布尔列的名字(通用回答按输出列名把 SQLite 取回的数字还原成时间 / 布尔)
TS_NAMES = frozenset(n for cols in COLUMNS.values() for n, k in cols if k == "ts")
BOOL_NAMES = frozenset(n for cols in COLUMNS.values() for n, k in cols if k == "bool")
