-- =====================================================================
-- GRMP 诊断脚本白名单 · 增量导入（2026-12-16）
-- =====================================================================
--
-- 适用前提：已导入过上一版的 163 条脚本。本文件只含相对那一版的**增量**，
-- 不要整份重导（整份见同目录 scripts.sql，共 183 条）。
--
-- 从 v1.7.0 升级到 v1.7.1(宽口径只读条目,可选导入:不导入不影响诊断技能与白名单申请,可以只导其中一部分)
--
--   新增   20 条 INSERT
--   更新   0 条 UPDATE
--
-- 全部脚本均为**只读查询**，只访问系统视图与系统表，不读业务数据、
-- 不含 DML/DDL、不修改任何对象。
--
-- 执行库（database_type）：appbusiness 的脚本 parameter_config 最前面带
--   {"key":"dbName","value":"","type":"String","autoAcquire":false}，
-- 中间件按调用时传入的 dbName 切到该业务库执行；postgres 的脚本不带 dbName，在 postgres 库执行。
-- 本文件里的 INSERT 带完整的执行库(database_type)与参数定义(parameter_config)。
--
-- 导入前请确认两处与现有规范的对齐：
--   1. `create_user` / `last_modify_user` 当前填 '999999999'，与上一版保持一致；
--      若要求填真实工号，请统一替换。
--   2. id 用 `grmp.script_config_seq.nextval`，不硬编码，避免与现有记录冲突。
--
-- =====================================================================
-- 一、新增 20 条
-- =====================================================================

-- [adhoc.activity] 会话明细全量（宽口径条目，按需调用，可选导入）
--   读取：pg_stat_activity（全部列）
--   用途：诊断技能没覆盖的会话问法（按应用、账号、状态、客户端端口、事务开始时刻等任意组合）由白名单取数技能取回全量后在本地筛选汇总；按会话开始时间升序，取前 limit 行（技能限制在 1000 以内）。在 postgres 库执行。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.activity', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT datid, datname, pid, sessionid, usesysid, usename, application_name, client_addr, client_hostname,
       client_port, backend_start, xact_start, query_start, state_change, waiting, enqueue, state,
       resource_pool, query_id, query, connection_info, unique_sql_id, trace_id
  FROM pg_stat_activity
 ORDER BY backend_start, pid
 LIMIT {{limit}}
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.asp_window] 时段内活跃会话采样明细（宽口径条目，按需调用，可选导入）
--   读取：gs_asp（全部列；只读落表样本，不读 ASP 内存视图）
--   用途：带起止时刻（begin_time、end_time，技能限制窗口不超过 2 小时），按采样时刻升序取前 limit 行，技能在本地按语句、等待事件、应用汇总。在 postgres 库执行。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.asp_window', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT sampleid, sample_time, need_flush_sample, databaseid, thread_id, sessionid, start_time, event, lwtid,
       psessionid, tlevel, smpid, userid, application_name, client_addr, client_hostname, client_port, query_id,
       unique_query_id, user_id, cn_id, unique_query, locktag, lockmode, block_sessionid, wait_status,
       global_sessionid, xact_start_time, query_start_time, state
  FROM gs_asp
 WHERE sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
   AND sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
 ORDER BY sample_time, sampleid, sessionid
 LIMIT {{limit}}
', '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.bgwriter] 检查点与后台写累计统计（宽口径条目，按需调用，可选导入）
--   读取：pg_stat_bgwriter（全部列）
--   用途：一行：定时与请求触发的检查点次数、检查点写盘与同步耗时、后台写与后端直接写的块数。在 postgres 库执行。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.bgwriter', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT checkpoints_timed, checkpoints_req, checkpoint_write_time, checkpoint_sync_time, buffers_checkpoint,
       buffers_clean, maxwritten_clean, buffers_backend, buffers_backend_fsync, buffers_alloc, stats_reset
  FROM pg_stat_bgwriter
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.database] 各库累计统计（宽口径条目，按需调用，可选导入）
--   读取：pg_stat_database（全部列）
--   用途：每库一行：提交、回滚、块读取与命中、行读写、临时文件、死锁与冲突计数，技能在本地按库比较。在 postgres 库执行。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.database', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT datid, datname, numbackends, xact_commit, xact_rollback, blks_read, blks_hit, tup_returned, tup_fetched,
       tup_inserted, tup_updated, tup_deleted, conflicts, temp_files, temp_bytes, deadlocks, blk_read_time,
       blk_write_time, stats_reset
  FROM pg_stat_database
 ORDER BY datname
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.db_conflicts] 各库恢复冲突计数（宽口径条目，按需调用，可选导入）
--   读取：pg_stat_database_conflicts（全部列：表空间、锁、快照、缓冲区钉住、死锁）
--   用途：备库上的查询因与日志回放冲突被取消的累计次数，每库一行，用来区分快照冲突与锁冲突。在 postgres 库执行。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.db_conflicts', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT datid, datname, confl_tablespace, confl_lock, confl_snapshot, confl_bufferpin, confl_deadlock
  FROM pg_stat_database_conflicts
 ORDER BY datname
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.locks] 锁明细全量（宽口径条目，按需调用，可选导入）
--   读取：pg_locks（全部列）
--   用途：未授予（等待中）的锁排在前面，取前 limit 行；技能在本地按对象、锁模式、会话汇总，回答阻塞链技能没覆盖的问法。在 postgres 库执行。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.locks', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT locktype, database, relation, page, tuple, bucket, virtualxid, transactionid, classid, objid, objsubid,
       virtualtransaction, pid, sessionid, mode, granted, fastpath, locktag, global_sessionid
  FROM pg_locks
 ORDER BY granted, pid, locktype
 LIMIT {{limit}}
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.prepared_xacts] 已准备未完成的两阶段事务（宽口径条目，按需调用，可选导入）
--   读取：pg_prepared_xacts（全部列）
--   用途：按准备时刻升序列出悬挂的两阶段事务（事务号、全局标识、准备时刻、账号、库），用来核对是否拖住事务号回收。在 postgres 库执行。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.prepared_xacts', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT transaction, gid, prepared, owner, database
  FROM pg_prepared_xacts
 ORDER BY prepared
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.repl_slots] 复制槽全量（宽口径条目，按需调用，可选导入）
--   读取：pg_replication_slots（全部列）
--   用途：每个复制槽一行：类型、是否在用、保留的日志位置与事务号，技能在本地找不活跃、拖住日志回收的槽。在 postgres 库执行。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.repl_slots', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT slot_name, plugin, slot_type, datoid, database, active, xmin, catalog_xmin, restart_lsn, dummy_standby,
       confirmed_flush
  FROM pg_replication_slots
 ORDER BY slot_name
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.replication] 复制连接全量（宽口径条目，按需调用，可选导入）
--   读取：pg_stat_replication（全部列）
--   用途：每个备库一行：发送、写入、刷盘、回放位置与同步状态，技能在本地比较各备库的落后情况。在 postgres 库执行。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.replication', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT pid, usesysid, usename, application_name, client_addr, client_hostname, client_port, backend_start,
       state, sender_sent_location, receiver_write_location, receiver_flush_location, receiver_replay_location,
       sync_priority, sync_state
  FROM pg_stat_replication
 ORDER BY application_name, pid
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.session_memory] 各会话内存占用汇总（宽口径条目，按需调用，可选导入）
--   读取：gs_session_memory_detail（按会话汇总：总分配、空闲、已用字节与内存上下文个数）
--   用途：按总分配降序，取前 limit 行，技能在本地与会话明细对照找内存大户。在 postgres 库执行。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.session_memory', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT sessid, sesstype, sum(totalsize) AS total_size, sum(freesize) AS free_size, sum(usedsize) AS used_size,
       count(*) AS context_count
  FROM gs_session_memory_detail
 GROUP BY sessid, sesstype
 ORDER BY sum(totalsize) DESC, sessid
 LIMIT {{limit}}
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.settings] 全部参数（宽口径条目，按需调用，可选导入）
--   读取：pg_settings（全部列）
--   用途：每个参数一行：现值、单位、类别、生效方式、来源、取值范围、默认值，技能在本地按名字或类别筛选。在 postgres 库执行。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.settings', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT name, setting, unit, category, short_desc, extra_desc, context, vartype, source, min_val, max_val,
       enumvals, boot_val, reset_val, sourcefile, sourceline
  FROM pg_settings
 ORDER BY name
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.statio_tables] 本库用户表块读取与缓存命中累计（宽口径条目，按需调用，可选导入）
--   读取：pg_statio_user_tables（全部列）
--   用途：按表的磁盘读块数降序，取前 limit 行：表、索引、TOAST 的读盘块数与缓存命中块数，技能在本地算命中率。切到业务库执行（appbusiness，带 dbName）。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.statio_tables', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT relid::bigint AS relid, schemaname::text AS schemaname, relname::text AS relname, heap_blks_read,
       heap_blks_hit, idx_blks_read, idx_blks_hit, toast_blks_read, toast_blks_hit, tidx_blks_read, tidx_blks_hit
  FROM pg_statio_user_tables
 ORDER BY heap_blks_read DESC, relid
 LIMIT {{limit}}
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.stmt_history_window] 时段内语句执行历史明细（宽口径条目，按需调用，可选导入）
--   读取：dbe_perf.statement_history（除二进制 details 外全部列，耗时单位微秒）
--   用途：带起止时刻（begin_time、end_time，技能限制窗口不超过 2 小时），按开始时刻升序取前 limit 行，技能在本地按语句、账号、应用汇总耗时与行数。在 postgres 库执行。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.stmt_history_window', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT db_name, schema_name, origin_node, user_name, application_name, client_addr, client_port,
       unique_query_id, debug_query_id, query, start_time, finish_time, slow_sql_threshold, transaction_id,
       thread_id, session_id, n_soft_parse, n_hard_parse, query_plan, n_returned_rows, n_tuples_fetched,
       n_tuples_returned, n_tuples_inserted, n_tuples_updated, n_tuples_deleted, n_blocks_fetched, n_blocks_hit,
       db_time, cpu_time, execution_time, parse_time, plan_time, rewrite_time, pl_execution_time,
       pl_compilation_time, data_io_time, net_send_info, net_recv_info, net_stream_send_info,
       net_stream_recv_info, lock_count, lock_time, lock_wait_count, lock_wait_time, lock_max_count, lwlock_count,
       lwlock_wait_count, lwlock_time, lwlock_wait_time, is_slow_sql, trace_id, advise
  FROM dbe_perf.statement_history
 WHERE start_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
   AND start_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
 ORDER BY start_time, unique_query_id
 LIMIT {{limit}}
', '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.table_sizes] 本库用户表空间占用（宽口径条目，按需调用，可选导入）
--   读取：pg_class、pg_namespace，pg_total_relation_size()、pg_relation_size()、pg_indexes_size()
--   用途：按总大小降序，取前 limit 行：总计、表、索引字节数与估算行数，技能在本地按模式或表名筛选。切到业务库执行（appbusiness，带 dbName）。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.table_sizes', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT n.nspname::text AS schemaname, c.relname::text AS relname, c.relkind::text AS relkind,
       c.reltuples::bigint AS reltuples, c.relpages::bigint AS relpages,
       pg_total_relation_size(c.oid) AS total_bytes, pg_relation_size(c.oid) AS table_bytes,
       pg_indexes_size(c.oid) AS index_bytes
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind = ''r'' AND c.oid >= 16384
 ORDER BY pg_total_relation_size(c.oid) DESC, c.oid
 LIMIT {{limit}}
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.thread_wait] 线程等待状态全量（宽口径条目，按需调用，可选导入）
--   读取：pg_thread_wait_status（全部列）
--   用途：有等待的线程排在前面，取前 limit 行；技能在本地按等待状态、等待事件、锁对象汇总。在 postgres 库执行。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.thread_wait', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT node_name, db_name, thread_name, query_id, tid, sessionid, lwtid, psessionid, tlevel, smpid,
       wait_status, wait_event, locktag, lockmode, block_sessionid, global_sessionid
  FROM pg_thread_wait_status
 ORDER BY CASE WHEN wait_status = ''none'' THEN 1 ELSE 0 END, sessionid, tid
 LIMIT {{limit}}
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.user_functions] 本库函数调用统计（宽口径条目，按需调用，可选导入）
--   读取：pg_stat_user_functions（全部列，耗时单位毫秒）
--   用途：按总耗时降序，取前 limit 行：调用次数、总耗时与自身耗时；需要 track_functions 打开才有数据。切到业务库执行（appbusiness，带 dbName）。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.user_functions', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT funcid::bigint AS funcid, schemaname::text AS schemaname, funcname::text AS funcname, calls, total_time,
       self_time
  FROM pg_stat_user_functions
 ORDER BY total_time DESC, funcid
 LIMIT {{limit}}
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.user_indexes] 本库用户索引扫描统计全量（宽口径条目，按需调用，可选导入）
--   读取：pg_stat_user_indexes（全部列）
--   用途：按模式、表、索引名排序，取前 limit 行：索引扫描次数与读取、取回行数，技能在本地找从未使用或很少使用的索引。切到业务库执行（appbusiness，带 dbName）。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.user_indexes', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT relid::bigint AS relid, indexrelid::bigint AS indexrelid, schemaname::text AS schemaname,
       relname::text AS relname, indexrelname::text AS indexrelname, idx_scan, idx_tup_read, idx_tup_fetch
  FROM pg_stat_user_indexes
 ORDER BY schemaname, relname, indexrelname
 LIMIT {{limit}}
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.user_tables] 本库用户表访问与清理统计全量（宽口径条目，按需调用，可选导入）
--   读取：pg_stat_user_tables（全部列）
--   用途：按活元组数降序，取前 limit 行：扫描次数、增删改行数、活死元组、最近清理与分析时间，技能在本地按表筛选汇总。切到业务库执行（appbusiness，带 dbName）。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.user_tables', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT relid::bigint AS relid, schemaname::text AS schemaname, relname::text AS relname, seq_scan, seq_tup_read,
       idx_scan, idx_tup_fetch, n_tup_ins, n_tup_upd, n_tup_del, n_tup_hot_upd, n_live_tup, n_dead_tup,
       to_char(last_vacuum, ''YYYY-MM-DD HH24:MI:SS'') AS last_vacuum,
       to_char(last_autovacuum, ''YYYY-MM-DD HH24:MI:SS'') AS last_autovacuum,
       to_char(last_analyze, ''YYYY-MM-DD HH24:MI:SS'') AS last_analyze,
       to_char(last_autoanalyze, ''YYYY-MM-DD HH24:MI:SS'') AS last_autoanalyze,
       vacuum_count, autovacuum_count, analyze_count, autoanalyze_count,
       to_char(last_data_changed, ''YYYY-MM-DD HH24:MI:SS'') AS last_data_changed
  FROM pg_stat_user_tables
 ORDER BY n_live_tup DESC, relid
 LIMIT {{limit}}
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.wlm_sessions] 资源管理下正在执行的作业（宽口径条目，按需调用，可选导入）
--   读取：gs_wlm_session_statistics（全部列：排队、耗时、内存、下盘、CPU、IO、告警、语句与计划）
--   用途：取前 limit 行，技能在本地按内存、下盘、CPU 排序找资源大户；需要资源管理相关开关打开才有数据。在 postgres 库执行。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.wlm_sessions', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT datid, dbname, schemaname, nodename, username, application_name, client_addr, client_hostname,
       client_port, query_band, pid, sessionid, block_time, start_time, duration, estimate_total_time,
       estimate_left_time, enqueue, resource_pool, control_group, estimate_memory, min_peak_memory,
       max_peak_memory, average_peak_memory, memory_skew_percent, spill_info, min_spill_size, max_spill_size,
       average_spill_size, spill_skew_percent, min_dn_time, max_dn_time, average_dn_time, dntime_skew_percent,
       min_cpu_time, max_cpu_time, total_cpu_time, cpu_skew_percent, min_peak_iops, max_peak_iops,
       average_peak_iops, iops_skew_percent, warning, queryid, query, query_plan, node_group, top_cpu_dn,
       top_mem_dn
  FROM gs_wlm_session_statistics
 ORDER BY start_time, pid
 LIMIT {{limit}}
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.xact_tables] 当前事务内的表级访问计数（宽口径条目，按需调用，可选导入）
--   读取：pg_stat_xact_user_tables（全部列）
--   用途：只含执行这条语句的事务内的访问计数（单条执行时通常全为 0），累计值看 adhoc.user_tables。切到业务库执行（appbusiness，带 dbName）。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.xact_tables', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT relid::bigint AS relid, schemaname::text AS schemaname, relname::text AS relname, seq_scan, seq_tup_read,
       idx_scan, idx_tup_fetch, n_tup_ins, n_tup_upd, n_tup_del, n_tup_hot_upd
  FROM pg_stat_xact_user_tables
 ORDER BY relid
 LIMIT {{limit}}
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- =====================================================================
-- 二、更新 0 条已有脚本（SQL 正文 / 参数定义 / 执行库）
-- =====================================================================

-- =====================================================================
-- 三、导入后自检
-- =====================================================================
-- 只数 SQL 脚本：管控 API 登记（scripts-api.sql，script_type = 'API'）也在 scene = 'AGENT' 里，导过它时不加 script_type 条件会多出那些条目。
-- 应为 183：
--   SELECT count(*) FROM grmp.script_config WHERE scene = 'AGENT' AND script_type = 'SQL';
-- 新增的 20 条应全部在列：
--   SELECT script_name FROM grmp.script_config WHERE script_name IN ('adhoc.activity','adhoc.asp_window','adhoc.bgwriter','adhoc.database','adhoc.db_conflicts','adhoc.locks','adhoc.prepared_xacts','adhoc.repl_slots','adhoc.replication','adhoc.session_memory','adhoc.settings','adhoc.statio_tables','adhoc.stmt_history_window','adhoc.table_sizes','adhoc.thread_wait','adhoc.user_functions','adhoc.user_indexes','adhoc.user_tables','adhoc.wlm_sessions','adhoc.xact_tables');
-- 更新应已生效（应返回 0 行；库编码为 UTF8 时 md5 与这里一致）：
--   SELECT c.script_name FROM grmp.script_config c
--     JOIN (VALUES
--     ('-', '-')) AS v(name, sum) ON c.script_name = v.name
--    WHERE md5(c.script_content) <> v.sum;
-- 参数定义也一起更新了的（应列出这些脚本、且 parameter_config 与 scripts.sql 里一致）：
--   SELECT script_name, parameter_config FROM grmp.script_config WHERE script_name IN ('-');
-- 执行库应与本版一致（appbusiness 应为 51 条，且都以 dbName 开头）：
--   SELECT count(*) FROM grmp.script_config WHERE scene = 'AGENT' AND script_type = 'SQL' AND database_type = 'appbusiness';
--   SELECT script_name FROM grmp.script_config WHERE scene = 'AGENT' AND script_type = 'SQL' AND database_type = 'appbusiness'
--      AND parameter_config NOT LIKE '[{"key":"dbName",%';     -- 应返回 0 行
