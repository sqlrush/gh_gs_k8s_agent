-- =====================================================================
-- GRMP 诊断脚本白名单 · 对齐到本版(与同目录 scripts.sql 同一版,共 184 条)
-- =====================================================================
--
-- 不管现在导到了哪一份增量,按下面做完就与本版一致,不用再按顺序导各份增量:
--   一、按脚本名更新(184 条 UPDATE)—— 整段执行。已登记的覆盖成本版的正文、执行库与参数定义;
--       还没登记的那几条更新 0 行,无害。
--   二、补登记(184 条 INSERT,每条前面标了脚本名)—— **只执行部署自检报「缺」的那几条**,
--       不要整段执行(已登记的再插一遍会多出同名记录)。
--   三、导入后自检。
--
-- 全部脚本均为**只读查询**,只访问系统视图与系统表,不读业务数据、不含 DML/DDL、不修改任何对象。
-- 执行库(database_type):appbusiness 的脚本 parameter_config 最前面带 dbName,中间件按调用时传入的库名切库;
--   postgres 的脚本不带 dbName,在 postgres 库执行。
-- `create_user` / `last_modify_user` 填 '999999999'(与以前各份一致;要求填真实工号时统一替换);
-- id 用 `grmp.script_config_seq.nextval`,不硬编码。
--
-- =====================================================================
-- 一、按脚本名更新 184 条(整段执行)
-- =====================================================================

UPDATE grmp.script_config
   SET script_content   = 'SELECT datid, datname, pid, sessionid, usesysid, usename, application_name, client_addr, client_hostname,
       client_port, backend_start, xact_start, query_start, state_change, waiting, enqueue, state,
       resource_pool, query_id, query, connection_info, unique_sql_id, trace_id
  FROM pg_stat_activity
 ORDER BY backend_start, pid
 LIMIT {{limit}}
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.activity';

UPDATE grmp.script_config
   SET script_content   = 'SELECT sampleid, sample_time, need_flush_sample, databaseid, thread_id, sessionid, start_time, event, lwtid,
       psessionid, tlevel, smpid, userid, application_name, client_addr, client_hostname, client_port, query_id,
       unique_query_id, user_id, cn_id, unique_query, locktag, lockmode, block_sessionid, wait_status,
       global_sessionid, xact_start_time, query_start_time, state
  FROM gs_asp
 WHERE sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
   AND sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
 ORDER BY sample_time, sampleid, sessionid
 LIMIT {{limit}}
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.asp_window';

UPDATE grmp.script_config
   SET script_content   = 'SELECT checkpoints_timed, checkpoints_req, checkpoint_write_time, checkpoint_sync_time, buffers_checkpoint,
       buffers_clean, maxwritten_clean, buffers_backend, buffers_backend_fsync, buffers_alloc, stats_reset
  FROM pg_stat_bgwriter
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.bgwriter';

UPDATE grmp.script_config
   SET script_content   = 'SELECT datid, datname, numbackends, xact_commit, xact_rollback, blks_read, blks_hit, tup_returned, tup_fetched,
       tup_inserted, tup_updated, tup_deleted, conflicts, temp_files, temp_bytes, deadlocks, blk_read_time,
       blk_write_time, stats_reset
  FROM pg_stat_database
 ORDER BY datname
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.database';

UPDATE grmp.script_config
   SET script_content   = 'SELECT datid, datname, confl_tablespace, confl_lock, confl_snapshot, confl_bufferpin, confl_deadlock
  FROM pg_stat_database_conflicts
 ORDER BY datname
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.db_conflicts';

UPDATE grmp.script_config
   SET script_content   = 'SELECT locktype, database, relation, page, tuple, bucket, virtualxid, transactionid, classid, objid, objsubid,
       virtualtransaction, pid, sessionid, mode, granted, fastpath, locktag, global_sessionid
  FROM pg_locks
 ORDER BY granted, pid, locktype
 LIMIT {{limit}}
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.locks';

UPDATE grmp.script_config
   SET script_content   = 'SELECT transaction, gid, prepared, owner, database
  FROM pg_prepared_xacts
 ORDER BY prepared
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.prepared_xacts';

UPDATE grmp.script_config
   SET script_content   = 'SELECT slot_name, plugin, slot_type, datoid, database, active, xmin, catalog_xmin, restart_lsn, dummy_standby,
       confirmed_flush
  FROM pg_replication_slots
 ORDER BY slot_name
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.repl_slots';

UPDATE grmp.script_config
   SET script_content   = 'SELECT pid, usesysid, usename, application_name, client_addr, client_hostname, client_port, backend_start,
       state, sender_sent_location, receiver_write_location, receiver_flush_location, receiver_replay_location,
       sync_priority, sync_state
  FROM pg_stat_replication
 ORDER BY application_name, pid
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.replication';

UPDATE grmp.script_config
   SET script_content   = 'SELECT sessid, sesstype, sum(totalsize) AS total_size, sum(freesize) AS free_size, sum(usedsize) AS used_size,
       count(*) AS context_count
  FROM gs_session_memory_detail
 GROUP BY sessid, sesstype
 ORDER BY sum(totalsize) DESC, sessid
 LIMIT {{limit}}
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.session_memory';

UPDATE grmp.script_config
   SET script_content   = 'SELECT name, setting, unit, category, short_desc, extra_desc, context, vartype, source, min_val, max_val,
       enumvals, boot_val, reset_val, sourcefile, sourceline
  FROM pg_settings
 ORDER BY name
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.settings';

UPDATE grmp.script_config
   SET script_content   = 'SELECT relid::bigint AS relid, schemaname::text AS schemaname, relname::text AS relname, heap_blks_read,
       heap_blks_hit, idx_blks_read, idx_blks_hit, toast_blks_read, toast_blks_hit, tidx_blks_read, tidx_blks_hit
  FROM pg_statio_user_tables
 ORDER BY heap_blks_read DESC, relid
 LIMIT {{limit}}
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.statio_tables';

UPDATE grmp.script_config
   SET script_content   = 'SELECT db_name, schema_name, origin_node, user_name, application_name, client_addr, client_port,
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
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.stmt_history_window';

UPDATE grmp.script_config
   SET script_content   = 'SELECT n.nspname::text AS schemaname, c.relname::text AS relname, c.relkind::text AS relkind,
       c.reltuples::bigint AS reltuples, c.relpages::bigint AS relpages,
       pg_total_relation_size(c.oid) AS total_bytes, pg_relation_size(c.oid) AS table_bytes,
       pg_indexes_size(c.oid) AS index_bytes
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind = ''r'' AND c.oid >= 16384
 ORDER BY pg_total_relation_size(c.oid) DESC, c.oid
 LIMIT {{limit}}
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.table_sizes';

UPDATE grmp.script_config
   SET script_content   = 'SELECT node_name, db_name, thread_name, query_id, tid, sessionid, lwtid, psessionid, tlevel, smpid,
       wait_status, wait_event, locktag, lockmode, block_sessionid, global_sessionid
  FROM pg_thread_wait_status
 ORDER BY CASE WHEN wait_status = ''none'' THEN 1 ELSE 0 END, sessionid, tid
 LIMIT {{limit}}
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.thread_wait';

UPDATE grmp.script_config
   SET script_content   = 'SELECT funcid::bigint AS funcid, schemaname::text AS schemaname, funcname::text AS funcname, calls, total_time,
       self_time
  FROM pg_stat_user_functions
 ORDER BY total_time DESC, funcid
 LIMIT {{limit}}
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.user_functions';

UPDATE grmp.script_config
   SET script_content   = 'SELECT relid::bigint AS relid, indexrelid::bigint AS indexrelid, schemaname::text AS schemaname,
       relname::text AS relname, indexrelname::text AS indexrelname, idx_scan, idx_tup_read, idx_tup_fetch
  FROM pg_stat_user_indexes
 ORDER BY schemaname, relname, indexrelname
 LIMIT {{limit}}
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.user_indexes';

UPDATE grmp.script_config
   SET script_content   = 'SELECT relid::bigint AS relid, schemaname::text AS schemaname, relname::text AS relname, seq_scan, seq_tup_read,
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
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.user_tables';

UPDATE grmp.script_config
   SET script_content   = 'SELECT datid, dbname, schemaname, nodename, username, application_name, client_addr, client_hostname,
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
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.wlm_sessions';

UPDATE grmp.script_config
   SET script_content   = 'SELECT relid::bigint AS relid, schemaname::text AS schemaname, relname::text AS relname, seq_scan, seq_tup_read,
       idx_scan, idx_tup_fetch, n_tup_ins, n_tup_upd, n_tup_del, n_tup_hot_upd
  FROM pg_stat_xact_user_tables
 ORDER BY relid
 LIMIT {{limit}}
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'adhoc.xact_tables';

UPDATE grmp.script_config
   SET script_content   = 'SELECT COALESCE(e.snap_name, b.snap_name)::text AS param_name,
       COALESCE(b.snap_setting, ''<absent>'')::text AS old_val,
       COALESCE(e.snap_setting, ''<absent>'')::text AS new_val,
       COALESCE(e.snap_unit, b.snap_unit, '''')::text AS unit,
       COALESCE(e.snap_context, b.snap_context, '''')::text AS context
  FROM (SELECT snap_node_name, snap_name, snap_setting, snap_unit, snap_context FROM snapshot.snap_global_config_settings WHERE snapshot_id = {{begin_snap}}) b
  FULL OUTER JOIN (SELECT snap_node_name, snap_name, snap_setting, snap_unit, snap_context FROM snapshot.snap_global_config_settings WHERE snapshot_id = {{end_snap}}) e
    ON b.snap_name = e.snap_name AND b.snap_node_name IS NOT DISTINCT FROM e.snap_node_name
 WHERE b.snap_setting IS DISTINCT FROM e.snap_setting
   AND EXISTS (SELECT 1 FROM snapshot.snap_global_config_settings WHERE snapshot_id = {{begin_snap}})
   AND EXISTS (SELECT 1 FROM snapshot.snap_global_config_settings WHERE snapshot_id = {{end_snap}})
 ORDER BY param_name
 LIMIT 200;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"begin_snap","value":"","type":"INTEGER","autoAcquire":false},{"key":"end_snap","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'change.config_diff';

UPDATE grmp.script_config
   SET script_content   = 'SELECT o.object_type::text AS object_type,
       COALESCE(n1.nspname::text, n2.nspname::text, n3.nspname::text, ''-'') AS schema_name,
       COALESCE(c.relname::text, p.proname::text, pkg.pkgname::text, o.object_oid::text) AS object_name,
       COALESCE(r.rolname::text, ''-'') AS creator,
       COALESCE(to_char(o.ctime, ''YYYY-MM-DD HH24:MI:SS''), '''') AS ctime,
       COALESCE(to_char(o.mtime, ''YYYY-MM-DD HH24:MI:SS''), '''') AS mtime,
       CASE WHEN ix.indisprimary THEN 1 WHEN NOT ix.indisprimary THEN 0 END AS is_primary
  FROM pg_catalog.pg_object o
  LEFT JOIN pg_class c ON c.oid = o.object_oid AND o.object_type NOT IN (''P'', ''S'', ''B'')
  LEFT JOIN pg_catalog.pg_index ix ON o.object_type = ''i'' AND ix.indexrelid = c.oid
  LEFT JOIN pg_namespace n1 ON n1.oid = c.relnamespace
  LEFT JOIN pg_proc p ON p.oid = o.object_oid AND o.object_type = ''P''
  LEFT JOIN pg_namespace n2 ON n2.oid = p.pronamespace
  LEFT JOIN pg_catalog.gs_package pkg ON pkg.oid = o.object_oid AND o.object_type IN (''S'', ''B'')
  LEFT JOIN pg_namespace n3 ON n3.oid = pkg.pkgnamespace
  LEFT JOIN pg_roles r ON r.oid = o.creator
 WHERE (o.ctime >= clock_timestamp() - (interval ''1 hour'' * {{hours}}) OR o.mtime >= clock_timestamp() - (interval ''1 hour'' * {{hours}}))
   AND COALESCE(n1.nspname::text, n2.nspname::text, n3.nspname::text, ''<unknown>'') NOT IN (''pg_catalog'',''information_schema'',''dbe_perf'',''snapshot'',''sys'',''pkg_service'',''cstore'',''db4ai'',''dbe_pldebugger'',''dbe_pldeveloper'',''pkg_util'',''blockchain'',''sqladvisor'',''dbe_sql_util'',''dolphin_catalog'',''performance_schema'')
   AND COALESCE(n1.nspname::text, n2.nspname::text, n3.nspname::text, ''<unknown>'') NOT LIKE ''pg_toast%''
   AND NOT EXISTS (
         SELECT 1 FROM pg_depend dep
          WHERE dep.objid = o.object_oid AND dep.deptype = ''e''
            AND dep.classid = CASE WHEN o.object_type = ''P'' THEN ''pg_catalog.pg_proc''::regclass
                                   WHEN o.object_type IN (''S'',''B'') THEN ''pg_catalog.gs_package''::regclass
                                   ELSE ''pg_catalog.pg_class''::regclass END
            AND dep.refclassid = ''pg_catalog.pg_extension''::regclass)
 ORDER BY GREATEST(COALESCE(o.mtime, o.ctime), COALESCE(o.ctime, o.mtime)) DESC
 LIMIT {{limit}};
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"hours","value":"","type":"INTEGER","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'change.recent_ddl';

UPDATE grmp.script_config
   SET script_content   = 'SELECT s.schemaname::text AS schema_name,
       s.relname::text AS table_name,
       pg_total_relation_size(s.relid)::bigint AS total_bytes,
       COALESCE(s.n_live_tup, 0)::bigint AS n_live_tup,
       COALESCE(s.n_dead_tup, 0)::bigint AS n_dead_tup,
       COALESCE(to_char(s.last_analyze, ''YYYY-MM-DD HH24:MI:SS''), '''') AS last_analyze,
       COALESCE(to_char(s.last_autoanalyze, ''YYYY-MM-DD HH24:MI:SS''), '''') AS last_autoanalyze,
       COALESCE(to_char(s.last_vacuum, ''YYYY-MM-DD HH24:MI:SS''), '''') AS last_vacuum,
       COALESCE(to_char(s.last_autovacuum, ''YYYY-MM-DD HH24:MI:SS''), '''') AS last_autovacuum
  FROM pg_stat_user_tables s
 WHERE GREATEST(
         COALESCE(s.last_analyze, ''1970-01-01''::timestamptz),
         COALESCE(s.last_autoanalyze, ''1970-01-01''::timestamptz),
         COALESCE(s.last_vacuum, ''1970-01-01''::timestamptz),
         COALESCE(s.last_autovacuum, ''1970-01-01''::timestamptz)
       ) >= clock_timestamp() - (interval ''1 hour'' * {{hours}})
 ORDER BY GREATEST(
         COALESCE(s.last_analyze, ''1970-01-01''::timestamptz),
         COALESCE(s.last_autoanalyze, ''1970-01-01''::timestamptz),
         COALESCE(s.last_vacuum, ''1970-01-01''::timestamptz),
         COALESCE(s.last_autovacuum, ''1970-01-01''::timestamptz)
       ) DESC
 LIMIT {{limit}};
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"hours","value":"","type":"INTEGER","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'change.recent_stats';

UPDATE grmp.script_config
   SET script_content   = 'SELECT CASE WHEN s.setdatabase = 0 THEN '''' ELSE COALESCE(d.datname::text, '''') END AS db_name,
       CASE WHEN s.setrole = 0 THEN '''' ELSE pg_get_userbyid(s.setrole)::text END AS role_name,
       CASE WHEN s.setdatabase = 0 THEN 0 ELSE 1 END AS per_db,
       CASE WHEN s.setrole = 0 THEN 0 ELSE 1 END AS per_role,
       s.cfg AS setting
  FROM (SELECT setdatabase, setrole, unnest(setconfig) AS cfg
          FROM pg_db_role_setting) s
  LEFT JOIN pg_database d ON d.oid = s.setdatabase
 ORDER BY per_db, per_role, db_name, role_name, setting
 LIMIT 500;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'config.db_role_settings';

UPDATE grmp.script_config
   SET script_content   = 'SELECT name,
       COALESCE(setting,'''')    AS setting,
       COALESCE(unit,'''')       AS unit,
       COALESCE(vartype,'''')    AS vartype,
       COALESCE(boot_val,'''')   AS boot_val,
       COALESCE(reset_val,'''')  AS reset_val,
       COALESCE(context,'''')    AS context,
       COALESCE(source,'''')     AS source,
       COALESCE(min_val,'''')    AS min_val,
       COALESCE(max_val,'''')    AS max_val,
       COALESCE(enumvals::text,'''') AS enumvals,
       COALESCE(category,'''')   AS category,
       COALESCE(short_desc,'''') AS short_desc
  FROM pg_settings
 ORDER BY name;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'config.settings';

UPDATE grmp.script_config
   SET script_content   = 'WITH s AS (
  SELECT a.sampleid, a.sample_time, a.databaseid, a.client_port,
         COALESCE(a.application_name, '''') AS app_name
    FROM gs_asp a
   WHERE a.sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
     AND a.sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
), m AS (
  SELECT date_trunc(''minute'', s.sample_time) AS minute_ts, count(DISTINCT s.sampleid) AS points
    FROM s
   GROUP BY date_trunc(''minute'', s.sample_time)
), g AS (
  SELECT date_trunc(''minute'', s.sample_time) AS minute_ts, s.app_name, count(*) AS cnt
    FROM s
   WHERE s.client_port IS NOT NULL
     AND (''{{datname}}'' IS NULL OR ''{{datname}}'' = ''''
          OR s.databaseid = (SELECT d.oid FROM pg_database d WHERE d.datname = ''{{datname}}''))
   GROUP BY date_trunc(''minute'', s.sample_time), s.app_name
)
SELECT to_char(m.minute_ts, ''YYYY-MM-DD HH24:MI:SS'') AS minute_ts,
       COALESCE(g.app_name, '''') AS app_name,
       COALESCE(g.cnt, 0) AS sample_rows,
       m.points AS sample_points,
       round(COALESCE(g.cnt, 0) * 1.0 / m.points, 2) AS avg_active
  FROM m
  LEFT JOIN g ON g.minute_ts = m.minute_ts
 ORDER BY m.minute_ts, COALESCE(g.cnt, 0) DESC, COALESCE(g.app_name, '''')
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"datname","value":"","type":"STRING","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'diag.asp_app_series';

UPDATE grmp.script_config
   SET script_content   = 'SELECT to_char(m.minute_ts, ''YYYY-MM-DD HH24:MI:SS'') AS minute_ts,
       COALESCE(g.unique_query_id, 0) AS sql_id,
       COALESCE(g.cnt, 0) AS sample_rows,
       m.points AS sample_points,
       round(COALESCE(g.cnt, 0) * 1.0 / m.points, 2) AS avg_active,
       COALESCE(g.query_sample, '''') AS query_sample
  FROM (SELECT date_trunc(''minute'', a.sample_time) AS minute_ts, count(DISTINCT a.sampleid) AS points
          FROM gs_asp a
         WHERE a.sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
           AND a.sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
         GROUP BY date_trunc(''minute'', a.sample_time)) m
  LEFT JOIN (SELECT date_trunc(''minute'', a.sample_time) AS minute_ts, a.unique_query_id,
                    count(*) AS cnt, substr(min(CAST(a.unique_query AS text)), 1, 80) AS query_sample
               FROM gs_asp a
               JOIN (SELECT b.unique_query_id
                       FROM gs_asp b
                      WHERE b.sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
                        AND b.sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
                        AND b.client_port IS NOT NULL
                        AND b.unique_query_id <> 0
                      GROUP BY b.unique_query_id
                      ORDER BY count(*) DESC, b.unique_query_id
                      LIMIT {{top}}) t ON t.unique_query_id = a.unique_query_id
              WHERE a.sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
                AND a.sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
                AND a.client_port IS NOT NULL
              GROUP BY date_trunc(''minute'', a.sample_time), a.unique_query_id) g
    ON g.minute_ts = m.minute_ts
 ORDER BY m.minute_ts, COALESCE(g.cnt, 0) DESC, COALESCE(g.unique_query_id, 0)
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"top","value":"","type":"INTEGER","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'diag.asp_sql_series';

UPDATE grmp.script_config
   SET script_content   = 'SELECT to_char(m.minute_ts, ''YYYY-MM-DD HH24:MI:SS'') AS minute_ts,
       COALESCE(g.wait_event, '''') AS wait_event,
       COALESCE(g.cnt, 0) AS sample_rows,
       m.points AS sample_points,
       round(COALESCE(g.cnt, 0) * 1.0 / m.points, 2) AS avg_active
  FROM (SELECT date_trunc(''minute'', a.sample_time) AS minute_ts, count(DISTINCT a.sampleid) AS points
          FROM gs_asp a
         WHERE a.sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
           AND a.sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
         GROUP BY date_trunc(''minute'', a.sample_time)) m
  LEFT JOIN (SELECT date_trunc(''minute'', a.sample_time) AS minute_ts,
                    COALESCE(NULLIF(CAST(a.event AS text), ''''), ''none'') AS wait_event,
                    count(*) AS cnt
               FROM gs_asp a
              WHERE a.sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
                AND a.sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
                AND a.client_port IS NOT NULL
              GROUP BY date_trunc(''minute'', a.sample_time), COALESCE(NULLIF(CAST(a.event AS text), ''''), ''none'')) g
    ON g.minute_ts = m.minute_ts
 ORDER BY m.minute_ts, COALESCE(g.cnt, 0) DESC, COALESCE(g.wait_event, '''')
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'diag.asp_wait_series';

UPDATE grmp.script_config
   SET script_content   = 'WITH cur AS (
    SELECT w.win, s.snap_unique_sql_id AS sql_id, s.snap_user_name AS user_name,
           s.snap_node_name AS node_name,
           count(CASE WHEN s.snapshot_id = w.b THEN 1 END) = 1 AND
           count(CASE WHEN s.snapshot_id = w.e THEN 1 END) = 1 AS complete,
           max(CASE WHEN s.snapshot_id = w.e THEN s.snap_n_calls END) -
             max(CASE WHEN s.snapshot_id = w.b THEN s.snap_n_calls END) AS calls,
           max(CASE WHEN s.snapshot_id = w.e THEN s.snap_db_time END) -
             max(CASE WHEN s.snapshot_id = w.b THEN s.snap_db_time END) AS db_us,
           max(CASE WHEN s.snapshot_id = w.e THEN s.snap_cpu_time END) -
             max(CASE WHEN s.snapshot_id = w.b THEN s.snap_cpu_time END) AS cpu_us,
           max(CASE WHEN s.snapshot_id = w.e THEN s.snap_data_io_time END) -
             max(CASE WHEN s.snapshot_id = w.b THEN s.snap_data_io_time END) AS io_us,
           substr(max(CASE WHEN s.snapshot_id = w.e THEN s.snap_query END), 1, 120) AS query_sample
      FROM (VALUES (1, {{cur_b}}, {{cur_e}}), (2, {{base_b}}, {{base_e}})) w(win,b,e)
      JOIN snapshot.snap_summary_statement s ON s.snapshot_id IN (w.b,w.e)
     WHERE s.snapshot_id IN ({{cur_b}}, {{cur_e}}, {{base_b}}, {{base_e}})
     GROUP BY w.win, w.b, w.e, s.snap_unique_sql_id, s.snap_user_name, s.snap_node_name
), totals AS (
    SELECT COALESCE(c.sql_id,b.sql_id) AS sql_id, max(c.user_name)::text AS user_name,
           sum(c.calls)::bigint AS cur_calls, sum(c.db_us)::bigint AS cur_us,
           bool_and(c.sql_id IS NULL OR (c.complete AND COALESCE(c.calls >= 0 AND c.db_us >= 0, false))) AS cur_valid,
           bool_and(c.sql_id IS NOT NULL AND b.sql_id IS NOT NULL AND b.complete AND
                    COALESCE(b.calls >= 0 AND b.db_us >= 0 AND (b.calls > 0 OR b.db_us = 0), false)) AS base_valid,
           sum(b.calls)::bigint AS base_calls, sum(b.db_us)::bigint AS base_us,
           CASE WHEN bool_and(c.sql_id IS NULL OR COALESCE(c.cpu_us >= 0, false)) THEN sum(c.cpu_us) END AS cpu_us,
           CASE WHEN bool_and(c.sql_id IS NULL OR COALESCE(c.io_us >= 0, false)) THEN sum(c.io_us) END AS io_us,
           max(c.query_sample) AS query_sample
      FROM (SELECT * FROM cur WHERE win = 1) c
      FULL OUTER JOIN (SELECT * FROM cur WHERE win = 2) b
        ON c.sql_id = b.sql_id AND c.user_name IS NOT DISTINCT FROM b.user_name
       AND c.node_name IS NOT DISTINCT FROM b.node_name
     GROUP BY COALESCE(c.sql_id,b.sql_id)
)
SELECT sql_id, user_name, cur_calls,
       CASE WHEN base_valid THEN base_calls END AS base_calls,
       round(cur_us / 1000.0, 2) AS cur_db_ms,
       CASE WHEN base_valid THEN round(base_us / 1000.0, 2) END AS base_db_ms,
       CASE WHEN base_valid THEN round((cur_us - base_us) / 1000.0, 2) END AS delta_db_ms,
       round(cur_us / 1000.0 / NULLIF(cur_calls,0), 2) AS cur_avg_ms,
       CASE WHEN base_valid THEN round(base_us / 1000.0 / NULLIF(base_calls,0), 2) END AS base_avg_ms,
       round(cpu_us / 1000.0, 2) AS cur_cpu_ms, round(io_us / 1000.0, 2) AS cur_io_ms,
       CASE WHEN base_valid THEN CASE WHEN base_calls = 0 THEN 1 ELSE 0 END END AS is_new_sql,
       query_sample
  FROM totals WHERE cur_valid AND cur_us > 0 AND cur_calls > 0
 ORDER BY delta_db_ms DESC NULLS LAST, cur_db_ms DESC, sql_id
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"cur_b","value":"","type":"INTEGER","autoAcquire":false},{"key":"cur_e","value":"","type":"INTEGER","autoAcquire":false},{"key":"base_b","value":"","type":"INTEGER","autoAcquire":false},{"key":"base_e","value":"","type":"INTEGER","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'diag.sql_baseline_compare';

UPDATE grmp.script_config
   SET script_content   = 'WITH samples AS (
  SELECT unique_query_id, db_time, cpu_time, lock_wait_time, start_time, query,
         md5(regexp_replace(nullif(trim(query_plan), ''''),
             ''("(?:[^"]|"")*")|''''(?:[^'''']|'''''''')*''''|\((?:cost|actual)[^)]*\)|[-+]?\m[0-9]+(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?\M'',
             ''\1'', ''g'')) AS plan_sig
    FROM dbe_perf.statement_history
   WHERE start_time >= ''{{begin_time}}''::timestamptz
     AND start_time <= ''{{end_time}}''::timestamptz
     AND unique_query_id <> 0
)
SELECT unique_query_id,
       count(*)::bigint AS exec_cnt,
       count(DISTINCT plan_sig)::bigint AS distinct_plans,
       round(min(db_time) / 1000.0, 2) AS min_ms,
       round(avg(db_time) / 1000.0, 2) AS avg_ms,
       round(max(db_time) / 1000.0, 2) AS max_ms,
       round(sum(db_time) / 1000.0, 2) AS total_ms,
       round(sum(cpu_time) / 1000.0, 2) AS cpu_ms,
       round(sum(lock_wait_time) / 1000.0, 2) AS lock_ms,
       to_char(min(start_time), ''YYYY-MM-DD HH24:MI:SS'') AS first_seen,
       to_char(max(start_time), ''YYYY-MM-DD HH24:MI:SS'') AS last_seen,
       substr(min(query), 1, 120) AS query_sample
  FROM samples
 GROUP BY unique_query_id
HAVING count(DISTINCT plan_sig) > 1
    OR (max(db_time) > 500000 AND max(db_time) > GREATEST(min(db_time), 1000) * 5)
 ORDER BY total_ms DESC
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'diag.sql_plan_drift';

UPDATE grmp.script_config
   SET script_content   = 'SELECT to_char(date_trunc(''minute'', h.start_time), ''YYYY-MM-DD HH24:MI:SS'') AS minute_ts,
       count(*)::bigint AS stmt_cnt,
       sum(CASE WHEN h.is_slow_sql THEN 1 ELSE 0 END)::bigint AS slow_cnt,
       round(avg(h.db_time) / 1000.0, 2) AS avg_ms,
       round(sum(h.db_time) / 1000.0, 2) AS total_ms,
       round(sum(h.cpu_time) / 1000.0, 2) AS cpu_ms,
       round(sum(h.data_io_time) / 1000.0, 2) AS io_ms,
       round(sum(h.lock_wait_time) / 1000.0, 2) AS lock_ms
  FROM dbe_perf.statement_history h
 WHERE h.start_time >= ''{{begin_time}}''::timestamptz
   AND h.start_time <= ''{{end_time}}''::timestamptz
 GROUP BY date_trunc(''minute'', h.start_time)
 ORDER BY date_trunc(''minute'', h.start_time)
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'diag.stmt_hist_series';

UPDATE grmp.script_config
   SET script_content   = 'SELECT n.nspname::text AS schema_name,
       c.relname::text AS table_name,
       pg_total_relation_size(c.oid)::bigint AS total_bytes,
       pg_relation_size(c.oid)::bigint AS heap_bytes,
       pg_indexes_size(c.oid)::bigint AS idx_bytes,
       c.reltuples::bigint AS est_rows,
       COALESCE(s.n_live_tup, 0)::bigint AS n_live_tup,
       COALESCE(s.n_dead_tup, 0)::bigint AS n_dead_tup,
       COALESCE(s.seq_scan, 0)::bigint AS seq_scan,
       COALESCE(s.seq_tup_read, 0)::bigint AS seq_tup_read,
       COALESCE(s.idx_scan, 0)::bigint AS idx_scan,
       COALESCE(s.n_tup_ins, 0)::bigint AS n_tup_ins,
       COALESCE(s.n_tup_upd, 0)::bigint AS n_tup_upd,
       COALESCE(s.n_tup_del, 0)::bigint AS n_tup_del,
       COALESCE(s.n_tup_hot_upd, 0)::bigint AS n_tup_hot_upd,
       COALESCE(s.autovacuum_count, 0)::bigint AS autovac_cnt,
       COALESCE(array_to_string(c.reloptions, '',''), '''') AS reloptions,
       (SELECT count(*) FROM pg_index i WHERE i.indrelid = c.oid)::bigint AS index_cnt,
       (SELECT count(*) FROM pg_constraint k WHERE k.conrelid = c.oid AND k.contype = ''f'')::bigint AS fk_out_cnt,
       (SELECT count(*) FROM pg_constraint k WHERE k.confrelid = c.oid AND k.contype = ''f'')::bigint AS fk_in_cnt
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
 WHERE c.relname = ANY(string_to_array(''{{names}}'', '',''))
   AND c.relkind IN (''r'', ''p'')
   AND n.nspname NOT IN (''pg_catalog'',''information_schema'',''dbe_perf'',''snapshot'')
 LIMIT 100;
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"names","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'diag.table_impact';

UPDATE grmp.script_config
   SET script_content   = 'SELECT s.snapshot_id,
       to_char(s.start_ts, ''YYYY-MM-DD HH24:MI:SS'') AS start_ts,
       w.snap_type::text AS wait_type,
       sum(w.snap_total_wait_time)::bigint AS total_wait_us,
       sum(w.snap_wait)::bigint AS wait_cnt
  FROM snapshot.snapshot s
  JOIN snapshot.snap_global_wait_events w ON w.snapshot_id = s.snapshot_id
 WHERE s.snapshot_id BETWEEN {{begin_snap}} AND {{end_snap}}
   AND w.snap_type IN (''LOCK_EVENT'', ''LWLOCK_EVENT'', ''IO_EVENT'', ''STATUS'')
 GROUP BY s.snapshot_id, s.start_ts, w.snap_type
 ORDER BY s.snapshot_id, total_wait_us DESC
 LIMIT 1000;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"begin_snap","value":"","type":"INTEGER","autoAcquire":false},{"key":"end_snap","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'diag.wdr_wait_series';

UPDATE grmp.script_config
   SET script_content   = 'SELECT a.pid,
       a.sessionid,
       COALESCE(a.datname::text, '''') AS datname,
       COALESCE(a.usename::text, '''') AS usename,
       COALESCE(a.application_name::text, '''') AS app_name,
       COALESCE(a.state::text, '''') AS state,
       COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - a.xact_start))::bigint, 0) AS xact_sec,
       COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - a.state_change))::bigint, 0) AS state_sec,
       (SELECT count(*) FROM pg_locks l WHERE l.pid = a.pid AND l.granted)::bigint AS held_locks,
       (SELECT count(*) FROM pg_locks l WHERE l.pid = a.pid AND l.granted AND l.mode NOT IN (''AccessShareLock'',''RowShareLock''))::bigint AS write_locks,
       (SELECT count(*) FROM pg_thread_wait_status w WHERE w.block_sessionid = a.sessionid)::bigint AS direct_waiters,
       (SELECT max(m.used_mem) FROM dbe_perf.session_memory m WHERE m.sessid = a.sessionid::text OR m.sessid LIKE concat(''%.'', a.sessionid::text))::bigint AS used_mem_mb,
       substr(COALESCE(a.query, ''''), 1, 160) AS query_sample
  FROM pg_stat_activity a
 WHERE a.pid = {{pid}} OR a.sessionid = {{pid}}
 LIMIT 5;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"pid","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'diag.xact_rollback_risk';

UPDATE grmp.script_config
   SET script_content   = 'SELECT a.pid,
       a.sessionid,
       CASE WHEN a.client_port IS NULL THEN 0 ELSE 1 END AS client_connection,
       COALESCE(a.datname::text, '''') AS datname,
       COALESCE(a.usename::text, '''') AS usename,
       COALESCE(a.application_name::text, '''') AS app_name,
       COALESCE(host(a.client_addr), ''local'') AS client_ip,
       COALESCE(a.state::text, '''') AS state,
       COALESCE(w.wait_status::text, '''') AS wait_status,
       COALESCE(w.wait_event::text, '''') AS wait_event,
       COALESCE(w.lockmode::text, '''') AS lockmode,
       COALESCE(w.block_sessionid, 0)::bigint AS block_sessionid,
       COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - a.xact_start))::bigint, 0) AS xact_sec,
       COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - a.query_start))::bigint, 0) AS query_sec,
       COALESCE(a.unique_sql_id, 0)::bigint AS unique_sql_id,
       substr(COALESCE(a.query, ''''), 1, 160) AS query_sample
  FROM pg_stat_activity a
  LEFT JOIN (
       SELECT DISTINCT ON (sessionid)
              sessionid, wait_status, wait_event, lockmode, block_sessionid
         FROM pg_thread_wait_status
        ORDER BY sessionid, CASE WHEN block_sessionid IS NOT NULL THEN 0 ELSE 1 END, wait_status
  ) w ON w.sessionid = a.sessionid
 WHERE a.pid <> pg_backend_pid()
   AND (a.state <> ''idle'' OR w.block_sessionid IS NOT NULL)
 ORDER BY CASE WHEN w.block_sessionid IS NOT NULL THEN 0 ELSE 1 END, xact_sec DESC, query_sec DESC
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'emergency.snapshot_capture';

UPDATE grmp.script_config
   SET script_content   = 'SELECT COALESCE(datname::text, '''') AS datname,
       COALESCE(usename::text, '''') AS usename,
       COALESCE(application_name::text, '''') AS app_name,
       COALESCE(host(client_addr), ''local'') AS client_ip,
       COALESCE(state::text, ''unknown'') AS state,
       count(*)::bigint AS conn_cnt,
       COALESCE(max(EXTRACT(EPOCH FROM (clock_timestamp() - xact_start)))::bigint, 0) AS max_xact_sec,
       COALESCE(max(EXTRACT(EPOCH FROM (clock_timestamp() - backend_start)))::bigint, 0) AS oldest_conn_sec,
       COALESCE(min(EXTRACT(EPOCH FROM (clock_timestamp() - backend_start)))::bigint, 0) AS newest_conn_sec,
       COALESCE(max(CASE WHEN state = ''idle''
                         THEN EXTRACT(EPOCH FROM (clock_timestamp() - state_change)) END)::bigint, 0) AS max_idle_sec
  FROM pg_stat_activity
 WHERE pid <> pg_backend_pid()
 GROUP BY 1, 2, 3, 4, 5
 ORDER BY conn_cnt DESC
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'env.app_connections';

UPDATE grmp.script_config
   SET script_content   = 'WITH guc_part AS (
    SELECT string_agg(concat(name::text, ''='', COALESCE(reset_val, '''')), ''|'' ORDER BY name::text) AS val
      FROM pg_settings
     WHERE reset_val IS DISTINCT FROM boot_val
       AND source NOT IN (''client'', ''override'')
       AND name::text NOT IN (''application_name'', ''client_encoding'', ''DateStyle'', ''TimeZone'',
                              ''lc_messages'', ''lc_monetary'', ''lc_numeric'', ''lc_time'')
),
role_part AS (
    SELECT string_agg(concat(setdatabase::text, '':'', setrole::text, ''='', COALESCE(array_to_string(setconfig, '',''), '''')), ''|'' ORDER BY setdatabase, setrole) AS val
      FROM pg_db_role_setting
),
rel_part AS (
    SELECT string_agg(concat(n.nspname::text, ''.'', c.relname::text, ''='', array_to_string(c.reloptions, '','')), ''|'' ORDER BY n.nspname::text, c.relname::text) AS val
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE c.reloptions IS NOT NULL
       AND n.nspname::text NOT IN (''pg_catalog'', ''information_schema'', ''dbe_perf'', ''snapshot'')
       AND n.nspname::text NOT LIKE ''pg_toast%''
),
stat_part AS (
    SELECT to_char(max(stats_reset), ''YYYY-MM-DD HH24:MI:SS'') AS val
      FROM pg_stat_database
     WHERE datname::text NOT IN (''template0'', ''template1'')
)
SELECT version()::text AS version,
       to_char(pg_postmaster_start_time(), ''YYYY-MM-DD HH24:MI:SS'') AS start_time,
       CASE WHEN pg_is_in_recovery() THEN 1 ELSE 0 END AS in_recovery,
       (SELECT count(*) FROM pg_settings
         WHERE reset_val IS DISTINCT FROM boot_val
           AND source NOT IN (''client'', ''override'')
           AND name::text NOT IN (''application_name'', ''client_encoding'', ''DateStyle'', ''TimeZone'',
                                  ''lc_messages'', ''lc_monetary'', ''lc_numeric'', ''lc_time''))::bigint AS nondefault_guc_cnt,
       md5(concat(
           COALESCE((SELECT val FROM guc_part), ''EMPTY''), ''#'',
           COALESCE((SELECT val FROM role_part), ''EMPTY''), ''#'',
           COALESCE((SELECT val FROM rel_part), ''EMPTY'')
       ))::text AS guc_md5,
       COALESCE((SELECT val FROM stat_part), '''')::text AS stats_reset;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'env.fingerprint';

UPDATE grmp.script_config
   SET script_content   = 'SELECT ''statement_history'' AS src,
       GREATEST(
           COALESCE((SELECT reltuples::bigint FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = ''pg_catalog'' AND c.relname = ''statement_history''), 0),
           CASE WHEN EXISTS (SELECT 1 FROM dbe_perf.statement_history LIMIT 1) THEN 1 ELSE 0 END
       )::bigint AS row_cnt,
       COALESCE((SELECT to_char(start_time, ''YYYY-MM-DD HH24:MI:SS'') FROM dbe_perf.statement_history ORDER BY start_time ASC LIMIT 1), '''') AS earliest,
       COALESCE((SELECT to_char(start_time, ''YYYY-MM-DD HH24:MI:SS'') FROM dbe_perf.statement_history ORDER BY start_time DESC LIMIT 1), '''') AS latest
UNION ALL
SELECT ''gs_asp'',
       GREATEST(
           COALESCE((SELECT reltuples::bigint FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = ''pg_catalog'' AND c.relname = ''gs_asp''), 0),
           CASE WHEN EXISTS (SELECT 1 FROM pg_catalog.gs_asp LIMIT 1) THEN 1 ELSE 0 END
       )::bigint,
       COALESCE((SELECT to_char(sample_time, ''YYYY-MM-DD HH24:MI:SS'') FROM pg_catalog.gs_asp ORDER BY sample_time ASC LIMIT 1), ''''),
       COALESCE((SELECT to_char(sample_time, ''YYYY-MM-DD HH24:MI:SS'') FROM pg_catalog.gs_asp ORDER BY sample_time DESC LIMIT 1), '''')
UNION ALL
SELECT concat(''stats_reset:'', datname::text),
       numbackends::bigint,
       COALESCE(to_char(stats_reset, ''YYYY-MM-DD HH24:MI:SS''), ''''),
       to_char(pg_postmaster_start_time(), ''YYYY-MM-DD HH24:MI:SS'')
  FROM pg_stat_database
 WHERE datname NOT IN (''template0'', ''template1'')
 ORDER BY 1;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'env.obs_coverage';

UPDATE grmp.script_config
   SET script_content   = 'SELECT name::text AS name, value
  FROM dbe_perf.os_runtime
 ORDER BY name;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'env.os_runtime';

UPDATE grmp.script_config
   SET script_content   = 'SELECT j.job_id,
       COALESCE(row_to_json(j)->>''job_name'', '''') AS job_name,
       COALESCE(j.dbname::text, '''') AS dbname,
       COALESCE(j.log_user::text, '''') AS log_user,
       COALESCE(j.job_status::text, '''') AS job_status,
       CASE WHEN (row_to_json(j)->>''enable'') IN (''true'', ''t'')
              OR ((row_to_json(j)->>''enable'') IS NULL AND COALESCE(j.job_status::text, '''') <> ''d'')
            THEN 1 ELSE 0 END AS is_enabled,
       COALESCE(j.interval::text, '''') AS interval_expr,
       COALESCE(to_char(j.last_start_date, ''YYYY-MM-DD HH24:MI:SS''), '''') AS last_start,
       COALESCE(to_char(j.last_end_date, ''YYYY-MM-DD HH24:MI:SS''), '''') AS last_end,
       COALESCE(to_char(j.next_run_date, ''YYYY-MM-DD HH24:MI:SS''), '''') AS next_run,
       COALESCE(j.failure_count, 0)::bigint AS failure_count
  FROM pg_catalog.pg_job j
 ORDER BY j.job_id
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'env.scheduled_jobs';

UPDATE grmp.script_config
   SET script_content   = 'WITH base AS (
    SELECT c.oid, c.parttype,
           n.nspname::text AS schema_name,
           c.relname::text AS table_name,
           c.reltuples::bigint AS est_rows,
           CASE WHEN c.parttype IN (''p'', ''s'')
                THEN GREATEST(c.relpages, COALESCE((
                  SELECT sum(p.relpages) FROM pg_partition p
                   WHERE p.parentid = c.oid
                      OR p.parentid IN (SELECT p1.oid FROM pg_partition p1 WHERE p1.parentid = c.oid)
                ), 0))::bigint
                ELSE c.relpages::bigint END AS relpages,
           (COALESCE(st.n_live_tup, 0) + COALESCE(st.n_dead_tup, 0) + COALESCE(st.n_tup_ins, 0))::bigint AS stat_tups,
           COALESCE(array_to_string(c.reloptions, '',''), '''') AS reloptions
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
      LEFT JOIN pg_stat_user_tables st ON st.relid = c.oid
     WHERE c.relkind IN (''r'', ''p'')
       AND n.nspname NOT IN (''pg_catalog'',''information_schema'',''dbe_perf'',''snapshot'',''sys'',''pkg_service'',''cstore'',''db4ai'',''dbe_pldebugger'',''dbe_pldeveloper'',''pkg_util'',''blockchain'',''sqladvisor'',''dbe_sql_util'',''dolphin_catalog'',''performance_schema'')
       AND n.nspname NOT LIKE ''pg_toast%''
       AND NOT EXISTS (
           SELECT 1 FROM pg_depend dep WHERE dep.classid = ''pg_catalog.pg_class''::regclass
             AND dep.objid = c.oid AND dep.deptype = ''e'' AND dep.refclassid = ''pg_catalog.pg_extension''::regclass)
),
candidates AS (
    (SELECT oid FROM base
      ORDER BY GREATEST(relpages * 8192, COALESCE(est_rows, 0) * 128, stat_tups * 128) DESC, oid DESC
      LIMIT GREATEST({{limit}} * 3, 50))
    UNION
    (SELECT oid FROM base WHERE parttype IN (''p'', ''s'') AND relpages = 0
      ORDER BY GREATEST(COALESCE(est_rows, 0), stat_tups) DESC, oid DESC
      LIMIT GREATEST({{limit}} * 3, 50))
    UNION
    (SELECT oid FROM base
      ORDER BY COALESCE(pg_total_relation_size(oid), 0) DESC, oid DESC
      LIMIT GREATEST({{limit}} * 3, 50))
),
cand AS (
    SELECT base.* FROM candidates JOIN base ON base.oid = candidates.oid
)
SELECT cand.schema_name,
       cand.table_name,
       pg_total_relation_size(cand.oid)::bigint AS total_bytes,
       pg_relation_size(cand.oid)::bigint AS table_bytes,
       cand.est_rows,
       cand.relpages,
       COALESCE(s.n_live_tup, 0)::bigint AS n_live_tup,
       COALESCE(s.n_dead_tup, 0)::bigint AS n_dead_tup,
       COALESCE(s.seq_scan, 0)::bigint AS seq_scan,
       COALESCE(s.idx_scan, 0)::bigint AS idx_scan,
       (SELECT count(*) FROM pg_index i WHERE i.indrelid = cand.oid)::bigint AS index_cnt,
       cand.reloptions,
       COALESCE(to_char(GREATEST(s.last_vacuum, s.last_autovacuum), ''YYYY-MM-DD HH24:MI:SS''), '''') AS last_vac,
       COALESCE(to_char(GREATEST(s.last_analyze, s.last_autoanalyze), ''YYYY-MM-DD HH24:MI:SS''), '''') AS last_ana
  FROM cand
  LEFT JOIN pg_stat_user_tables s ON s.relid = cand.oid
 ORDER BY total_bytes DESC
 LIMIT {{limit}};
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'env.top_tables';

UPDATE grmp.script_config
   SET script_content   = 'SELECT ''version'' AS item, version() AS val
UNION ALL
SELECT ''start_time'', to_char(pg_postmaster_start_time(), ''YYYY-MM-DD HH24:MI:SS'')
UNION ALL
SELECT ''db_now'', to_char(clock_timestamp(), ''YYYY-MM-DD HH24:MI:SS'')
UNION ALL
SELECT ''timezone'', current_setting(''TimeZone'')
UNION ALL
SELECT ''in_recovery'', CASE WHEN pg_is_in_recovery() THEN ''1'' ELSE ''0'' END
UNION ALL
SELECT concat(''db_collate:'', d.datname::text), COALESCE(d.datcollate::text, '''')
  FROM pg_database d
 WHERE NOT d.datistemplate
UNION ALL
SELECT concat(''db_compat:'', d.datname::text), COALESCE(d.datcompatibility::text, '''')
  FROM pg_database d
 WHERE NOT d.datistemplate
UNION ALL
SELECT concat(''rel:'', n.nspname::text, ''.'', c.relname::text), c.relkind::text
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE (n.nspname = ''pg_catalog'' AND c.relname IN (''pg_object'',''pg_job'',''pg_statistic_history'',''pg_statistic_lock'',''gs_sql_limit'',''gs_asp''))
    OR (n.nspname = ''dbe_perf'' AND c.relname IN (''os_runtime'',''instance_time'',''statement'',''statement_history'',''memory_node_detail'',''pg_indexes_verbose''))
    OR (n.nspname = ''snapshot'' AND c.relname IN (''snapshot'',''snap_global_config_settings'',''snap_summary_statement''))
UNION ALL
SELECT concat(''col:'', n.nspname::text, ''.'', c.relname::text, ''.'', a.attname::text), ''1''
  FROM pg_attribute a
  JOIN pg_class c ON c.oid = a.attrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE a.attnum > 0 AND NOT a.attisdropped
   AND (
     (n.nspname = ''pg_catalog'' AND c.relname = ''pg_stat_user_tables'' AND a.attname IN (''last_seq_scan'',''last_idx_scan''))
     OR (n.nspname = ''pg_catalog'' AND c.relname = ''pg_stat_user_indexes'' AND a.attname = ''last_idx_scan'')
     OR (n.nspname = ''pg_catalog'' AND c.relname = ''pg_stat_activity'' AND a.attname = ''xlog_quantity'')
     OR (n.nspname = ''dbe_perf'' AND c.relname = ''statement'' AND a.attname IN (''net_trans_time'',''srt1_q''))
     OR (n.nspname = ''dbe_perf'' AND c.relname = ''statement_history'' AND a.attname IN (''used_memory'',''parent_query_id'',''parent_unique_sql_id'',''net_trans_time''))
     OR (n.nspname = ''pg_catalog'' AND c.relname = ''pg_object'' AND a.attname = ''valid'')
   )
UNION ALL
SELECT concat(''func:'', p.proname::text), ''1''
  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE n.nspname IN (''pg_catalog'',''dbe_perf'')
   AND p.proname IN (''gs_get_explain'',''gs_get_kernel_info'',''gs_lwlock_status'',''create_wdr_snapshot'')
GROUP BY 1, 2
ORDER BY 1;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'env.version_probe';

UPDATE grmp.script_config
   SET script_content   = 'SELECT count(*)::bigint AS total_snaps,
       COALESCE(min(snapshot_id), 0)::bigint AS min_snap_id,
       COALESCE(max(snapshot_id), 0)::bigint AS max_snap_id,
       COALESCE(to_char(min(start_ts), ''YYYY-MM-DD HH24:MI:SS''), '''') AS earliest_ts,
       COALESCE(to_char(max(end_ts), ''YYYY-MM-DD HH24:MI:SS''), '''') AS latest_ts,
       COALESCE(sum(CASE WHEN start_ts >= clock_timestamp() - interval ''24 hours'' THEN 1 ELSE 0 END), 0)::bigint AS snaps_24h,
       COALESCE(sum(CASE WHEN start_ts >= clock_timestamp() - interval ''7 days'' THEN 1 ELSE 0 END), 0)::bigint AS snaps_7d
  FROM snapshot.snapshot;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'env.wdr_coverage';

UPDATE grmp.script_config
   SET script_content   = 'SELECT s.snapshot_id,
       to_char(s.start_ts, ''YYYY-MM-DD HH24:MI:SS'') AS start_ts,
       to_char(s.end_ts, ''YYYY-MM-DD HH24:MI:SS'') AS end_ts,
       max(CASE WHEN t.snap_stat_name = ''DB_TIME'' THEN t.snap_value END)::bigint AS db_time,
       max(CASE WHEN t.snap_stat_name = ''CPU_TIME'' THEN t.snap_value END)::bigint AS cpu_time,
       max(CASE WHEN t.snap_stat_name = ''DATA_IO_TIME'' THEN t.snap_value END)::bigint AS data_io_time,
       max(CASE WHEN t.snap_stat_name = ''NET_SEND_TIME'' THEN t.snap_value END)::bigint AS net_send_time,
       d.xact_commit::bigint AS xact_commit,
       d.xact_rollback::bigint AS xact_rollback,
       d.blks_read::bigint AS blks_read,
       d.blks_hit::bigint AS blks_hit,
       d.temp_bytes::bigint AS temp_bytes,
       d.deadlocks::bigint AS deadlocks
  FROM snapshot.snapshot s
  LEFT JOIN snapshot.snap_global_instance_time t
    ON t.snapshot_id = s.snapshot_id AND t.snapshot_id BETWEEN {{begin_snap}} AND {{end_snap}}
  LEFT JOIN (
       SELECT snapshot_id,
              sum(snap_xact_commit) AS xact_commit,
              sum(snap_xact_rollback) AS xact_rollback,
              sum(snap_blks_read) AS blks_read,
              sum(snap_blks_hit) AS blks_hit,
              sum(snap_temp_bytes) AS temp_bytes,
              sum(snap_deadlocks) AS deadlocks
         FROM snapshot.snap_summary_stat_database
        WHERE snapshot_id BETWEEN {{begin_snap}} AND {{end_snap}}
        GROUP BY snapshot_id
  ) d ON d.snapshot_id = s.snapshot_id
 WHERE s.snapshot_id BETWEEN {{begin_snap}} AND {{end_snap}}
 GROUP BY s.snapshot_id, s.start_ts, s.end_ts, d.xact_commit, d.xact_rollback, d.blks_read, d.blks_hit, d.temp_bytes, d.deadlocks
 ORDER BY s.snapshot_id
 LIMIT 500;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"begin_snap","value":"","type":"INTEGER","autoAcquire":false},{"key":"end_snap","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'env.wdr_load_series';

UPDATE grmp.script_config
   SET script_content   = 'SELECT pid, unique_sql_id, query, query_start
  FROM pg_stat_activity
 WHERE unique_sql_id = {{sql_id}}
   AND state = ''active''
   AND pid <> pg_backend_pid()
 ORDER BY query_start
 LIMIT 1;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"sql_id","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'explain.active_pid';

UPDATE grmp.script_config
   SET script_content   = 'SELECT schema_name, query
FROM dbe_perf.statement_history
WHERE unique_query_id = {{sid}}
  AND query NOT LIKE ''/* missing SQL statement%''
ORDER BY start_time DESC
LIMIT 1;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'explain.from_history';

UPDATE grmp.script_config
   SET script_content   = 'SELECT query, user_name FROM dbe_perf.statement
WHERE unique_sql_id = {{sid}}
  AND query IS NOT NULL
  AND LENGTH(TRIM(query)) > 0
LIMIT 1;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'explain.from_statement';

UPDATE grmp.script_config
   SET script_content   = 'SELECT ''version'' AS item, version() AS detail
UNION ALL
SELECT concat(''func:'', p.proname::text) AS item, pg_get_function_arguments(p.oid) AS detail
  FROM pg_proc p
 WHERE p.proname IN (''gs_get_explain'', ''gs_get_kernel_info'');
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'explain.kernel_funcs';

UPDATE grmp.script_config
   SET script_content   = 'SELECT db_name::text, schema_name, query,
       to_char(start_time, ''YYYY-MM-DD HH24:MI:SS.US'') AS start_time,
       round(db_time / 1000.0, 1) AS db_time_ms,
       round(extract(epoch FROM (finish_time - start_time))::numeric * 1000, 3) AS elapsed_ms,
       n_returned_rows, n_tuples_returned, n_tuples_fetched,
       query_plan
  FROM dbe_perf.statement_history
 WHERE unique_query_id = {{sid}}
   AND length(query_plan) > 0
 ORDER BY start_time DESC
 LIMIT 8;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'explain.plan_from_history';

UPDATE grmp.script_config
   SET script_content   = 'EXPLAIN (ANALYZE false, BUFFERS false, FORMAT TEXT) {{sql}}
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"sql","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'explain.plan_text';

UPDATE grmp.script_config
   SET script_content   = 'EXPLAIN (ANALYZE false, BUFFERS false, FORMAT TEXT) {{sql}}
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"sql","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'explain.plan_text_analyze';

UPDATE grmp.script_config
   SET script_content   = 'SELECT n.nspname::text AS nspname, c.relname::text AS relname
FROM pg_class c
LEFT JOIN pg_namespace n ON c.relnamespace = n.oid
WHERE c.relname IN ({{names}}) AND c.relkind IN (''r'',''v'',''p'',''m'',''f'');
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"names","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'explain.relation_schemas';

UPDATE grmp.script_config
   SET script_content   = 'SELECT gs_get_explain({{pid}}::bigint) AS plan;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"pid","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'explain.runtime_plan';

UPDATE grmp.script_config
   SET script_content   = 'SELECT gs_get_explain({{pid}}::integer) AS plan;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"pid","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'explain.runtime_plan_int4';

UPDATE grmp.script_config
   SET script_content   = 'SELECT pid, unique_sql_id, query, query_start, state
  FROM pg_stat_activity
 WHERE pid = {{pid}}
 LIMIT 1;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"pid","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'explain.session_by_pid';

UPDATE grmp.script_config
   SET script_content   = 'SELECT setting FROM pg_settings WHERE name=''archive_mode'';
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.archive_mode';

UPDATE grmp.script_config
   SET script_content   = 'SELECT s.node_name AS node_name,
       s.archive_node AS archive_node,
       s.restart_lsn AS archive_lsn,
       s.current_xlog_location AS current_lsn,
       CASE WHEN COALESCE(s.restart_lsn, '''') = '''' OR COALESCE(s.current_xlog_location, '''') = '''' THEN NULL
            ELSE pg_xlog_location_diff(s.current_xlog_location, s.restart_lsn)::bigint END AS lag_bytes,
       CASE WHEN gs_pitr_get_warning_for_xlog_force_recycle() THEN 1 ELSE 0 END AS force_recycle_warn,
       to_char(now(), ''YYYY-MM-DD HH24:MI:SS'') AS now
  FROM gs_global_archive_status s
 ORDER BY s.node_name;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.archive_status';

UPDATE grmp.script_config
   SET script_content   = 'SELECT checkpoints_timed, checkpoints_req FROM pg_stat_bgwriter;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.bgwriter';

UPDATE grmp.script_config
   SET script_content   = 'SELECT COALESCE(query,'''') q, count(*) c, sum(count(*)) OVER () AS total
FROM pg_stat_activity
WHERE state=''active'' AND COALESCE(query,'''')<>'''' AND client_port IS NOT NULL
GROUP BY query ORDER BY c DESC LIMIT 1;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.conn_concentration';

UPDATE grmp.script_config
   SET script_content   = 'SELECT COALESCE(state,''<null>'') AS state, count(*) AS cnt
FROM pg_stat_activity
WHERE sessionid <> 0
GROUP BY state
ORDER BY cnt DESC;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.conn_states';

UPDATE grmp.script_config
   SET script_content   = 'SELECT deadlocks, xact_commit, xact_rollback
FROM pg_stat_database WHERE datname=current_database();
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.db_concurrency';

UPDATE grmp.script_config
   SET script_content   = 'WITH samples AS (
  SELECT a.sampleid, a.sample_time, a.databaseid, a.cn_id, a.sessionid,
         a.start_time, a.xact_start_time, a.client_port
    FROM gs_asp a
   WHERE a.sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
     AND a.sample_time < CAST(''{{end_time}}'' AS TIMESTAMP)
), target AS (
  SELECT oid FROM pg_database
   WHERE ''{{datname}}'' IS NULL OR ''{{datname}}'' = '''' OR datname = ''{{datname}}''
), coverage AS (
  SELECT count(DISTINCT sampleid) AS points,
         count(DISTINCT date_trunc(''minute'', sample_time)) AS minutes_seen,
         min(sample_time) AS first_sample, max(sample_time) AS last_sample
    FROM samples
), transactions AS (
  SELECT s.databaseid, s.cn_id, s.sessionid, s.start_time, s.xact_start_time,
         max(s.sample_time) AS last_seen,
         floor(extract(epoch FROM (max(s.sample_time) - s.xact_start_time)))::bigint AS age_seconds
    FROM samples s JOIN target d ON d.oid = s.databaseid
   WHERE s.client_port IS NOT NULL AND s.xact_start_time IS NOT NULL
     AND s.sessionid IS NOT NULL AND s.sample_time >= s.xact_start_time
   GROUP BY s.databaseid, s.cn_id, s.sessionid, s.start_time, s.xact_start_time
  HAVING extract(epoch FROM (max(s.sample_time) - s.xact_start_time)) >= {{threshold_s}}
)
SELECT c.points AS sample_points, c.minutes_seen AS covered_minutes,
       to_char(c.first_sample, ''YYYY-MM-DD HH24:MI:SS'') AS first_sample,
       to_char(c.last_sample, ''YYYY-MM-DD HH24:MI:SS'') AS last_sample,
       (SELECT count(*) FROM target) AS database_found,
       (SELECT count(*) FROM transactions) AS matched,
       t.cn_id AS node_id, t.sessionid::text AS session_id,
       to_char(t.xact_start_time, ''YYYY-MM-DD HH24:MI:SS'') AS started,
       to_char(t.last_seen, ''YYYY-MM-DD HH24:MI:SS'') AS last_seen, t.age_seconds AS age_seconds
  FROM coverage c LEFT JOIN transactions t ON 1 = 1
 ORDER BY t.age_seconds DESC NULLS LAST, t.cn_id, t.sessionid, t.xact_start_time
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"datname","value":"","type":"STRING","autoAcquire":false},{"key":"threshold_s","value":"","type":"INTEGER","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.hist_long_xact';

UPDATE grmp.script_config
   SET script_content   = 'SELECT count(*) AS cnt FROM pg_index WHERE NOT indisvalid;
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.invalid_index';

UPDATE grmp.script_config
   SET script_content   = 'SELECT ''now'' AS item, to_char(now(), ''YYYY-MM-DD HH24:MI:SS'') AS value
UNION ALL
SELECT ''postmaster_start'', to_char(pg_postmaster_start_time(), ''YYYY-MM-DD HH24:MI:SS'')
UNION ALL
SELECT ''stats_reset'', COALESCE(to_char(max(stats_reset), ''YYYY-MM-DD HH24:MI:SS''), '''')
  FROM pg_stat_database
UNION ALL
SELECT ''db_time_us'', COALESCE(sum(value), 0)::text
  FROM dbe_perf.global_instance_time WHERE stat_name = ''DB_TIME''
UNION ALL
SELECT ''cpu_time_us'', COALESCE(sum(value), 0)::text
  FROM dbe_perf.global_instance_time WHERE stat_name = ''CPU_TIME''
UNION ALL
SELECT ''xact_commit'', COALESCE(sum(xact_commit), 0)::text FROM pg_stat_database
UNION ALL
SELECT ''xact_rollback'', COALESCE(sum(xact_rollback), 0)::text FROM pg_stat_database
UNION ALL
SELECT ''deadlocks'', COALESCE(sum(deadlocks), 0)::text FROM pg_stat_database
UNION ALL
SELECT ''temp_bytes'', COALESCE(sum(temp_bytes), 0)::text FROM pg_stat_database
UNION ALL
SELECT ''blks_read'', COALESCE(sum(blks_read), 0)::text FROM pg_stat_database
UNION ALL
SELECT ''blks_hit'', COALESCE(sum(blks_hit), 0)::text FROM pg_stat_database
UNION ALL
SELECT ''ckpt_timed'', COALESCE(sum(checkpoints_timed), 0)::text FROM pg_stat_bgwriter
UNION ALL
SELECT ''ckpt_req'', COALESCE(sum(checkpoints_req), 0)::text FROM pg_stat_bgwriter;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.live_counters';

UPDATE grmp.script_config
   SET script_content   = 'SELECT type  AS wait_class,
       event AS event,
       sum(wait)            AS waits,
       sum(total_wait_time) AS wait_us
  FROM dbe_perf.global_wait_events
 WHERE upper(type) NOT IN (''STATUS'',''NONE'')
 GROUP BY type, event
HAVING sum(wait) > 0;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.live_waits';

UPDATE grmp.script_config
   SET script_content   = 'SELECT pid,
       COALESCE(usename,'''') AS usename,
       state,
       waiting,
       EXTRACT(EPOCH FROM (now()-xact_start))   AS xact_age_s,
       EXTRACT(EPOCH FROM (now()-state_change)) AS state_age_s,
       COALESCE(query,'''') AS query
FROM pg_stat_activity
WHERE state IN (''active'',''idle in transaction'') AND xact_start IS NOT NULL
  AND client_port IS NOT NULL
  AND pid <> pg_backend_pid()
ORDER BY xact_start
LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.long_xact';

UPDATE grmp.script_config
   SET script_content   = 'SELECT
  CASE WHEN sum(blks_hit)+sum(blks_read)=0 THEN 100
       ELSE round(100.0*sum(blks_hit)/(sum(blks_hit)+sum(blks_read)),2) END AS cache_hit_pct,
  (SELECT count(*) FROM pg_stat_activity WHERE sessionid <> 0)::bigint AS numbackends,
  (SELECT setting::bigint FROM pg_settings WHERE name=''max_connections'') AS max_conn,
  pg_is_in_recovery() AS in_recovery,
  (SELECT COALESCE(EXTRACT(EPOCH FROM now()-min(xact_start)),0)::bigint
   FROM pg_stat_activity
   WHERE state IN (''active'',''idle in transaction'') AND xact_start IS NOT NULL
     AND client_port IS NOT NULL) AS oldest_xact_s
FROM pg_stat_database;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.overview';

UPDATE grmp.script_config
   SET script_content   = 'SELECT n.nspname::text AS schema,
       c.relname::text AS "table",
       count(*)  AS parts,
       COALESCE(max(CASE p.partstrategy WHEN ''r'' THEN ''r'' WHEN ''i'' THEN ''i'' WHEN ''l'' THEN ''l''
                                        WHEN ''a'' THEN ''a'' WHEN ''h'' THEN ''h'' WHEN ''n'' THEN ''n''
                                        ELSE ''?'' END), '''') AS strategy
  FROM pg_partition p
  JOIN pg_class c     ON c.oid = p.parentid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE p.parttype = ''p''
   AND n.nspname NOT IN (''pg_catalog'',''information_schema'',''snapshot'',''dbe_perf'',
                         ''dbe_pldeveloper'',''cstore'',''pg_toast'')
 GROUP BY n.nspname, c.relname
 ORDER BY parts DESC;
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.partitions';

UPDATE grmp.script_config
   SET script_content   = 'SELECT count(*) AS cnt FROM pg_prepared_xacts;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.prepared_xacts';

UPDATE grmp.script_config
   SET script_content   = 'SELECT r.application_name,
       COALESCE(r.client_addr::text,'''') AS client_addr,
       r.state, r.sync_state,
       pg_xlog_location_diff(r.sender_sent_location, r.receiver_replay_location)::bigint AS lag_bytes,
       p.primary_lsn,
       r.sender_sent_location     AS sent_lsn,
       r.receiver_write_location  AS write_lsn,
       r.receiver_flush_location  AS flush_lsn,
       r.receiver_replay_location AS replay_lsn,
       pg_xlog_location_diff(p.primary_lsn, r.sender_sent_location)                AS send_lag_bytes,
       pg_xlog_location_diff(r.sender_sent_location, r.receiver_write_location)    AS write_lag_bytes,
       pg_xlog_location_diff(r.receiver_write_location, r.receiver_flush_location) AS flush_lag_bytes,
       pg_xlog_location_diff(r.receiver_flush_location, r.receiver_replay_location) AS replay_lag_bytes,
       w.receiver_received_location AS received_lsn,
       pg_xlog_location_diff(w.sender_sent_location, w.receiver_received_location) AS net_lag_bytes
FROM pg_stat_replication r
     CROSS JOIN (SELECT CASE WHEN pg_is_in_recovery() THEN NULL
                             ELSE pg_current_xlog_location()::text END AS primary_lsn) p
     LEFT JOIN pg_stat_get_wal_senders() w ON w.pid = r.pid;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.replication';

UPDATE grmp.script_config
   SET script_content   = 'SELECT
  unique_sql_id::text,
  LEFT(REGEXP_REPLACE(query, ''\s+'', '' '', ''g''), 180) AS query,
  n_calls AS calls,
  ROUND((total_elapse_time/NULLIF(n_calls,0))/1000::numeric, 2) AS avg_ms,
  ROUND(total_elapse_time/1000000::numeric, 2) AS total_sec,
  ROUND(cpu_time/1000000::numeric, 2) AS cpu_sec,
  n_returned_rows AS rows,
  user_name
FROM dbe_perf.statement
WHERE (total_elapse_time/NULLIF(n_calls,0))/1000 > {{threshold_ms}}
  AND n_calls > 0
ORDER BY total_elapse_time/NULLIF(n_calls,0) DESC
LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"threshold_ms","value":"","type":"INTEGER","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.slow_sql';

UPDATE grmp.script_config
   SET script_content   = 'SELECT ''snap_at'' AS item,
       to_char((SELECT start_ts FROM snapshot.snapshot WHERE snapshot_id = {{snap}}),
               ''YYYY-MM-DD HH24:MI:SS'') AS value
UNION ALL
SELECT ''db_time_us'', COALESCE(sum(snap_value), 0)::text
  FROM snapshot.snap_global_instance_time WHERE snapshot_id = {{snap}} AND snap_stat_name = ''DB_TIME''
UNION ALL
SELECT ''cpu_time_us'', COALESCE(sum(snap_value), 0)::text
  FROM snapshot.snap_global_instance_time WHERE snapshot_id = {{snap}} AND snap_stat_name = ''CPU_TIME''
UNION ALL
SELECT ''xact_commit'', COALESCE(sum(snap_xact_commit), 0)::text
  FROM snapshot.snap_summary_stat_database WHERE snapshot_id = {{snap}}
UNION ALL
SELECT ''xact_rollback'', COALESCE(sum(snap_xact_rollback), 0)::text
  FROM snapshot.snap_summary_stat_database WHERE snapshot_id = {{snap}}
UNION ALL
SELECT ''deadlocks'', COALESCE(sum(snap_deadlocks), 0)::text
  FROM snapshot.snap_summary_stat_database WHERE snapshot_id = {{snap}}
UNION ALL
SELECT ''temp_bytes'', COALESCE(sum(snap_temp_bytes), 0)::text
  FROM snapshot.snap_summary_stat_database WHERE snapshot_id = {{snap}}
UNION ALL
SELECT ''blks_read'', COALESCE(sum(snap_blks_read), 0)::text
  FROM snapshot.snap_summary_stat_database WHERE snapshot_id = {{snap}}
UNION ALL
SELECT ''blks_hit'', COALESCE(sum(snap_blks_hit), 0)::text
  FROM snapshot.snap_summary_stat_database WHERE snapshot_id = {{snap}}
UNION ALL
SELECT ''ckpt_timed'', COALESCE(sum(snap_checkpoints_timed), 0)::text
  FROM snapshot.snap_global_bgwriter_stat WHERE snapshot_id = {{snap}}
UNION ALL
SELECT ''ckpt_req'', COALESCE(sum(snap_checkpoints_req), 0)::text
  FROM snapshot.snap_global_bgwriter_stat WHERE snapshot_id = {{snap}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"snap","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.snap_counters';

UPDATE grmp.script_config
   SET script_content   = 'SELECT snap_type  AS wait_class,
       snap_event AS event,
       sum(snap_wait)            AS waits,
       sum(snap_total_wait_time) AS wait_us
  FROM snapshot.snap_global_wait_events
 WHERE snapshot_id = {{snap}}
   AND upper(snap_type) NOT IN (''STATUS'',''NONE'')
 GROUP BY snap_type, snap_event
HAVING sum(snap_wait) > 0;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"snap","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.snap_waits';

UPDATE grmp.script_config
   SET script_content   = 'SELECT tbl_name, frozen_pages, cur_pages, frozen_tuples, live_tuples,
       stat_columns, last_analyze, last_autoanalyze
FROM (
  SELECT concat(n.nspname::text, ''.'', c.relname::text) AS tbl_name,
         c.relpages AS frozen_pages,
         pg_relation_size(c.oid) / current_setting(''block_size'')::bigint AS cur_pages,
         c.reltuples::bigint AS frozen_tuples,
         COALESCE(t.n_live_tup, 0) AS live_tuples,
         (SELECT count(*) FROM pg_stats s
           WHERE s.schemaname = n.nspname AND s.tablename = c.relname) AS stat_columns,
         COALESCE(to_char(t.last_analyze, ''YYYY-MM-DD HH24:MI:SS''), ''never'') AS last_analyze,
         COALESCE(to_char(t.last_autoanalyze, ''YYYY-MM-DD HH24:MI:SS''), ''never'') AS last_autoanalyze
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  LEFT JOIN pg_stat_user_tables t ON t.relid = c.oid
  WHERE c.relkind = ''r'' AND n.nspname NOT IN {{schema_filter}}
    AND (c.reltuples > {{min_rows}}
         OR pg_relation_size(c.oid) / current_setting(''block_size'')::bigint > {{min_pages}})
) x
ORDER BY (stat_columns = 0 OR frozen_pages = 0) DESC,
         CASE WHEN frozen_pages > 0
              THEN abs(cur_pages - frozen_pages) * 1.0 / frozen_pages
              ELSE 0 END DESC,
         cur_pages DESC
LIMIT {{limit}};
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"min_rows","value":"","type":"INTEGER","autoAcquire":false},{"key":"min_pages","value":"","type":"INTEGER","autoAcquire":false},{"key":"schema_filter","value":"","type":"STRING","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.stale_stats';

UPDATE grmp.script_config
   SET script_content   = 'SELECT b.is_standby,
       b.receive_lsn,
       b.replay_lsn,
       CASE WHEN b.replay_lsn <> ''0/0''
            THEN pg_xlog_location_diff(b.receive_lsn, b.replay_lsn) END     AS replay_gap_bytes,
       to_char(b.replay_ts, ''YYYY-MM-DD HH24:MI:SS'')                       AS last_replay_at,
       date_part(''epoch'', clock_timestamp() - b.replay_ts)::bigint         AS replay_delay_s,
       n.receiver_count,
       row_to_json(w)->>''receiver_pid''                                     AS receiver_pid,
       row_to_json(w)->>''state''                                            AS receiver_state,
       row_to_json(w)->>''peer_role''                                        AS peer_role,
       row_to_json(w)->>''peer_state''                                       AS peer_state,
       row_to_json(w)->>''sender_flush_location''                            AS primary_flush_lsn,
       row_to_json(w)->>''receiver_received_location''                       AS received_lsn,
       row_to_json(w)->>''receiver_write_location''                          AS write_lsn,
       row_to_json(w)->>''receiver_flush_location''                          AS flush_lsn,
       row_to_json(w)->>''sync_percent''                                     AS sync_percent,
       row_to_json(w)->>''channel''                                          AS channel,
       COALESCE((SELECT setting FROM pg_settings WHERE name = ''max_standby_streaming_delay''), '''') AS max_standby_streaming_delay,
       COALESCE((SELECT setting FROM pg_settings WHERE name = ''recovery_min_apply_delay''), '''')    AS recovery_min_apply_delay,
       COALESCE((SELECT setting FROM pg_settings WHERE name = ''enable_dcf''), '''')                  AS enable_dcf
  FROM (SELECT CASE WHEN pg_is_in_recovery() THEN 1 ELSE 0 END AS is_standby,
               CASE WHEN pg_is_in_recovery()
                    THEN pg_last_xlog_receive_location()::text END AS receive_lsn,
               CASE WHEN pg_is_in_recovery()
                    THEN substring(pg_last_xlog_replay_location()::text FROM ''[0-9A-Fa-f]+/[0-9A-Fa-f]+'') END AS replay_lsn,
               CASE WHEN pg_is_in_recovery()
                    THEN pg_last_xact_replay_timestamp() END AS replay_ts) b
  CROSS JOIN (SELECT count(*) AS receiver_count FROM pg_stat_get_wal_receiver()) n
  LEFT JOIN pg_stat_get_wal_receiver() w ON 1 = 1;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.standby_replay';

UPDATE grmp.script_config
   SET script_content   = 'SELECT COALESCE(to_char(stats_reset, ''YYYY-MM-DD HH24:MI:SS''), ''never'') AS stats_reset,
       COALESCE(EXTRACT(EPOCH FROM (now() - stats_reset)), -1) AS window_seconds
FROM pg_stat_database
WHERE datname = current_database();
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.stats_window';

UPDATE grmp.script_config
   SET script_content   = 'SELECT ''database'' AS kind,
       d.datname  AS name,
       CASE WHEN has_database_privilege(d.oid, ''CONNECT'')
            THEN pg_database_size(d.oid)::bigint END AS bytes
  FROM pg_database d
 WHERE d.datallowconn
UNION ALL
SELECT ''tablespace'' AS kind,
       t.spcname    AS name,
       CASE WHEN has_tablespace_privilege(t.oid, ''CREATE'')
              OR t.oid = (SELECT dattablespace FROM pg_database WHERE datname = current_database())
            THEN pg_tablespace_size(t.oid)::bigint END AS bytes
  FROM pg_tablespace t
 ORDER BY bytes DESC NULLS LAST;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.storage';

UPDATE grmp.script_config
   SET script_content   = 'SELECT ''peers_configured'' AS item,
       (SELECT count(*)::text FROM pg_settings
         WHERE name LIKE ''replconninfo%'' AND COALESCE(setting,'''') <> '''') AS value
UNION ALL
SELECT ''in_recovery'' AS item, pg_is_in_recovery()::text AS value
UNION ALL
SELECT ''sync_commit'' AS item,
       COALESCE((SELECT setting FROM pg_settings WHERE name=''synchronous_commit''),'''') AS value
UNION ALL
SELECT ''standby_names'' AS item,
       COALESCE((SELECT setting FROM pg_settings WHERE name=''synchronous_standby_names''),'''') AS value;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.sync_commit';

UPDATE grmp.script_config
   SET script_content   = 'SELECT CASE WHEN s.schemaname = ''pg_toast'' THEN pn.nspname::text ELSE s.schemaname::text END AS schema,
       CASE WHEN s.schemaname = ''pg_toast'' THEN pc.relname::text ELSE s.relname::text END AS "table",
       CASE WHEN s.schemaname = ''pg_toast'' THEN 1 ELSE 0 END AS is_toast,
       s.n_tup_ins, s.n_tup_upd, s.n_tup_del,
       CASE WHEN s.schemaname = ''pg_toast'' THEN pg_relation_size(s.relid) END AS toast_bytes
  FROM pg_stat_all_tables s
  LEFT JOIN pg_class pc     ON s.schemaname = ''pg_toast'' AND pc.reltoastrelid = s.relid
  LEFT JOIN pg_namespace pn ON pn.oid = pc.relnamespace
 WHERE s.n_tup_ins + s.n_tup_upd + s.n_tup_del > 0
   AND ((s.schemaname <> ''pg_toast''
         AND s.schemaname NOT IN (''pg_catalog'',''information_schema'',''snapshot'',''dbe_perf'',''dbe_pldeveloper'',''cstore''))
     OR (s.schemaname = ''pg_toast'' AND pn.nspname IS NOT NULL
         AND pn.nspname NOT IN (''pg_catalog'',''information_schema'',''snapshot'',''dbe_perf'',''dbe_pldeveloper'',''cstore'',''pg_toast'')))
 ORDER BY s.last_data_changed DESC NULLS LAST
 LIMIT {{limit}};
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.table_writes';

UPDATE grmp.script_config
   SET script_content   = 'SELECT ''enable_thread_pool'' AS item,
       COALESCE((SELECT setting FROM pg_settings WHERE name=''enable_thread_pool''),'''') AS value
UNION ALL
SELECT ''thread_pool_attr'' AS item,
       COALESCE((SELECT setting FROM pg_settings WHERE name=''thread_pool_attr''),'''') AS value
UNION ALL
SELECT ''max_connections'' AS item,
       COALESCE((SELECT setting FROM pg_settings WHERE name=''max_connections''),'''') AS value
UNION ALL
SELECT ''real_sessions'' AS item,
       (SELECT count(*)::text FROM pg_stat_activity WHERE sessionid <> 0) AS value;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.thread_pool';

UPDATE grmp.script_config
   SET script_content   = 'SELECT concat(s.schemaname::text, ''.'', s.indexrelname::text) AS idx_name,
       s.relname::text AS table_name,
       s.idx_scan,
       s.idx_tup_read,
       s.idx_tup_fetch,
       pg_relation_size(s.indexrelid) AS idx_bytes,
       CASE WHEN i.indisprimary THEN 1 ELSE 0 END AS indisprimary,
       CASE WHEN i.indisunique THEN 1 ELSE 0 END AS indisunique,
       COALESCE(ts.seq_scan, 0) AS table_seq_scan,
       COALESCE(ts.idx_scan, 0) AS table_idx_scan
FROM pg_stat_user_indexes s
JOIN pg_index i ON i.indexrelid = s.indexrelid
LEFT JOIN pg_stat_user_tables ts ON ts.relid = s.relid
WHERE pg_relation_size(s.indexrelid) > {{min_bytes}}
  AND s.schemaname NOT IN {{schema_filter}}
ORDER BY s.idx_scan ASC, pg_relation_size(s.indexrelid) DESC
LIMIT {{limit}};
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"min_bytes","value":"","type":"INTEGER","autoAcquire":false},{"key":"schema_filter","value":"","type":"STRING","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.unused_index';

UPDATE grmp.script_config
   SET script_content   = 'SELECT slot_name,
       COALESCE(slot_type,'''')            AS slot_type,
       COALESCE(database,'''')             AS database,
       active::text                      AS active,
       COALESCE(restart_lsn::text,'''')    AS restart_lsn,
       pg_current_xlog_location()::text  AS current_lsn,
       CASE WHEN restart_lsn::text LIKE ''%/%''
             AND upper(restart_lsn::text) NOT IN (''0/0'', ''FFFFFFFF/FFFFFFFF'')
            THEN pg_xlog_location_diff(pg_current_xlog_location(), restart_lsn)
       END                               AS lag_bytes
  FROM pg_replication_slots
 ORDER BY lag_bytes DESC NULLS LAST, slot_name;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.wal_slots';

UPDATE grmp.script_config
   SET script_content   = 'SELECT sessionid::text AS sessionid,
       pid::text AS pid,
       usename,
       application_name,
       EXTRACT(EPOCH FROM (now() - query_start)) AS query_age_s,
       unique_sql_id::text AS unique_sql_id,
       substr(query, 1, 120) AS query
  FROM pg_stat_activity
 WHERE state = ''active''
   AND pid <> pg_backend_pid()
   AND (lower(ltrim(query)) LIKE ''insert%'' OR lower(ltrim(query)) LIKE ''update%''
        OR lower(ltrim(query)) LIKE ''delete%'' OR lower(ltrim(query)) LIKE ''merge%''
        OR lower(ltrim(query)) LIKE ''copy%'' OR lower(ltrim(query)) LIKE ''call%'')
 ORDER BY query_start
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.write_sessions';

UPDATE grmp.script_config
   SET script_content   = 'SELECT unique_sql_id::text,
       LEFT(REGEXP_REPLACE(COALESCE(NULLIF(REGEXP_REPLACE(query, ''^(\s*(--[^\n]*(\n|$)|/\*([^*]|\*+[^*/])*\*+/))+\s*'', ''''), ''''), query),
                          ''\s+'', '' '', ''g''), 80) AS query,
       n_calls AS calls,
       n_tuples_written AS rows_written,
       ROUND(total_elapse_time/1000000::numeric, 2) AS total_sec
  FROM (SELECT unique_sql_id,
               max(query) AS query,
               sum(n_calls) AS n_calls,
               sum(n_tuples_inserted + n_tuples_updated + n_tuples_deleted) AS n_tuples_written,
               sum(total_elapse_time) AS total_elapse_time
          FROM dbe_perf.statement
         GROUP BY unique_sql_id) s
 WHERE n_tuples_written > 0
 ORDER BY n_tuples_written DESC
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.write_sql';

UPDATE grmp.script_config
   SET script_content   = 'SELECT sessionid::text AS sessionid,
       pid::text AS pid,
       usename,
       application_name,
       state,
       xlog_quantity,
       unique_sql_id::text AS unique_sql_id,
       substr(query, 1, 120) AS query
  FROM pg_stat_activity
 WHERE xlog_quantity > 0
   AND pid <> pg_backend_pid()
 ORDER BY xlog_quantity DESC
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.xlog_by_session';

UPDATE grmp.script_config
   SET script_content   = 'SELECT pg_current_xlog_location()::text AS lsn,
       to_char(clock_timestamp(), ''YYYY-MM-DD HH24:MI:SS.US'') AS at;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.xlog_position';

UPDATE grmp.script_config
   SET script_content   = 'SELECT w.sessionid       AS sessionid,
       w.block_sessionid AS block_sessionid
  FROM pg_thread_wait_status w
 WHERE w.block_sessionid IS NOT NULL
   AND w.block_sessionid <> 0
   AND w.block_sessionid <> w.sessionid;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'lockwait.chain';

UPDATE grmp.script_config
   SET script_content   = 'WITH s AS (
  SELECT a.sessionid, a.block_sessionid, a.event, a.lockmode, a.locktag,
         a.unique_query_id, a.unique_query, a.sample_time
    FROM gs_asp a
   WHERE a.sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
     AND a.sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
     AND a.block_sessionid IS NOT NULL AND a.block_sessionid <> 0
), g AS (
  SELECT sessionid, block_sessionid,
         COALESCE(event, '''') AS event, COALESCE(lockmode, '''') AS lockmode,
         COALESCE(locktag, '''') AS locktag, unique_query_id,
         count(*) AS samples, min(sample_time) AS first_seen, max(sample_time) AS last_seen,
         max(substr(COALESCE(unique_query, ''''), 1, 300)) AS query
    FROM s
   GROUP BY sessionid, block_sessionid, COALESCE(event, ''''), COALESCE(lockmode, ''''),
            COALESCE(locktag, ''''), unique_query_id
), d AS (
  SELECT g.*, CASE WHEN g.locktag <> '''' THEN COALESCE(locktag_decode(g.locktag), '''') ELSE '''' END AS decoded
    FROM g
)
SELECT d.sessionid AS waiter_sessionid,
       d.block_sessionid AS holder_sessionid,
       d.event AS wait_event,
       d.lockmode AS waiter_mode,
       d.locktag AS locktag,
       d.decoded AS lock_decoded,
       COALESCE((SELECT n.nspname || ''.'' || c.relname
                   FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                  WHERE c.oid = CAST(NULLIF(substring(d.decoded from ''relation:([0-9]+)''), '''') AS oid)
                    AND substring(d.decoded from ''database:([0-9]+)'')
                        = (SELECT CAST(oid AS text) FROM pg_database WHERE datname = current_database())), '''') AS lock_object,
       d.unique_query_id AS waiter_sql_id,
       d.query AS waiter_query,
       d.samples AS samples,
       to_char(d.first_seen, ''YYYY-MM-DD HH24:MI:SS'') AS first_seen,
       to_char(d.last_seen, ''YYYY-MM-DD HH24:MI:SS'') AS last_seen
  FROM d
 ORDER BY d.samples DESC, d.sessionid
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'lockwait.hist_pairs';

UPDATE grmp.script_config
   SET script_content   = 'WITH s AS (
  SELECT a.sessionid, a.block_sessionid, a.state, a.event, a.unique_query_id, a.unique_query,
         a.application_name, a.client_addr, a.xact_start_time, a.sample_time
    FROM gs_asp a
   WHERE a.sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
     AND a.sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
), w AS (
  SELECT sessionid, block_sessionid FROM s
   WHERE block_sessionid IS NOT NULL AND block_sessionid <> 0
), ids AS (
  SELECT sessionid AS sid FROM w UNION SELECT block_sessionid FROM w
), r AS (
  SELECT s.sessionid, s.state, s.event, s.unique_query_id, s.unique_query,
         s.application_name, s.client_addr, s.xact_start_time, s.sample_time,
         row_number() OVER (PARTITION BY s.sessionid ORDER BY s.sample_time DESC) AS rn,
         count(*) OVER (PARTITION BY s.sessionid) AS samples
    FROM s
   WHERE s.sessionid IN (SELECT sid FROM ids)
)
SELECT r.sessionid AS sessionid,
       COALESCE(r.state, '''') AS state,
       COALESCE(r.event, '''') AS last_event,
       r.unique_query_id AS sql_id,
       substr(COALESCE(r.unique_query, ''''), 1, 300) AS query,
       COALESCE(r.application_name, '''') AS application_name,
       COALESCE(host(r.client_addr), '''') AS client_addr,
       COALESCE(to_char(r.xact_start_time, ''YYYY-MM-DD HH24:MI:SS''), '''') AS xact_start,
       r.samples AS samples
  FROM r
 WHERE r.rn = 1
 ORDER BY r.sessionid
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'lockwait.hist_sessions';

UPDATE grmp.script_config
   SET script_content   = 'WITH r AS (
  SELECT min(sample_time) AS lo, max(sample_time) AS hi FROM gs_asp
)
SELECT name AS item, setting AS value
  FROM pg_settings
 WHERE name IN (''enable_asp'', ''asp_sample_interval'', ''asp_flush_rate'', ''asp_retention_days'',
                ''asp_flush_mode'', ''asp_sample_num'')
UNION ALL
SELECT ''samples_in_window'', CAST(count(*) AS text)
  FROM gs_asp
 WHERE sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
   AND sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
UNION ALL
SELECT ''table_first'', COALESCE(to_char(r.lo, ''YYYY-MM-DD HH24:MI:SS''), '''') FROM r
UNION ALL
SELECT ''table_last'', COALESCE(to_char(r.hi, ''YYYY-MM-DD HH24:MI:SS''), '''') FROM r
UNION ALL
SELECT ''now'', to_char(now(), ''YYYY-MM-DD HH24:MI:SS'');
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'lockwait.hist_status';

UPDATE grmp.script_config
   SET script_content   = 'SELECT w.pid                         AS waiter_pid,
       COALESCE(w.sessionid, 0)      AS waiter_sessionid,
       w.mode                        AS waiter_mode,
       h.pid                         AS holder_pid,
       COALESCE(h.sessionid, 0)      AS holder_sessionid,
       h.mode                        AS holder_mode,
       w.locktype                    AS locktype,
       CASE WHEN c.relname IS NULL THEN '''' ELSE concat(n.nspname::text, ''.'', c.relname::text) END AS lock_object,
       COALESCE(w.locktag, '''')       AS locktag,
       round(date_part(''epoch'', clock_timestamp() - wa.query_start)::numeric, 1) AS waiter_wait_s,
       COALESCE(wa.usename::text, '''') AS waiter_user,
       COALESCE(wa.application_name, '''') AS waiter_app,
       COALESCE(substr(wa.query, 1, 300), '''')       AS waiter_query,
       COALESCE(ha.state, '''')        AS holder_state,
       COALESCE(ha.usename::text, '''') AS holder_user,
       COALESCE(ha.application_name, '''') AS holder_app,
       round(date_part(''epoch'', clock_timestamp() - ha.xact_start)::numeric, 1) AS holder_xact_age_s,
       COALESCE(substr(ha.query, 1, 300), '''')       AS holder_query
  FROM pg_locks w
  JOIN pg_locks h
    ON h.locktag = w.locktag AND h.granted AND h.pid <> w.pid
  LEFT JOIN pg_class c     ON c.oid = w.relation
  LEFT JOIN pg_namespace n ON n.oid = c.relnamespace
  LEFT JOIN pg_stat_activity wa ON wa.pid = w.pid
  LEFT JOIN pg_stat_activity ha ON ha.pid = h.pid
 WHERE w.granted = false
 ORDER BY waiter_wait_s DESC NULLS FIRST -- 未知时长（见上）排最前，不许沉底
 LIMIT {{limit}};
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'lockwait.pairs';

UPDATE grmp.script_config
   SET script_content   = 'WITH root AS (
    SELECT pid, sessionid, datname::text AS datname, usename::text AS usename,
           COALESCE(application_name::text, '''') AS app_name,
           COALESCE(host(client_addr), ''local'') AS client_ip,
           COALESCE(client_port, 0) AS client_port,
           COALESCE(state::text, '''') AS state,
           backend_start, xact_start, query_start, state_change,
           unique_sql_id, substr(COALESCE(query, ''''), 1, 200) AS cur_query
      FROM pg_stat_activity
     WHERE pid = {{pid}}
     LIMIT 1
)
SELECT ''session'' AS row_kind,
       r.pid::bigint AS id_val,
       r.app_name,
       r.client_ip,
       r.state,
       COALESCE(to_char(r.xact_start, ''YYYY-MM-DD HH24:MI:SS''), '''') AS ts_start,
       COALESCE(to_char(r.state_change, ''YYYY-MM-DD HH24:MI:SS''), '''') AS ts_end,
       COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - r.xact_start))::bigint, 0) AS dur_sec,
       r.cur_query AS detail
  FROM root r
UNION ALL
SELECT ''hist_sql'',
       h.unique_query_id::bigint,
       COALESCE(h.application_name::text, ''''),
       COALESCE(h.client_addr::text, ''''),
       CASE WHEN h.is_slow_sql THEN ''slow'' ELSE ''normal'' END,
       COALESCE(to_char(h.start_time, ''YYYY-MM-DD HH24:MI:SS''), ''''),
       COALESCE(to_char(h.finish_time, ''YYYY-MM-DD HH24:MI:SS''), ''''),
       round(h.db_time / 1000000.0)::bigint,
       substr(COALESCE(h.query, ''''), 1, 200)
  FROM dbe_perf.statement_history h
  JOIN root r ON h.session_id = r.sessionid
 WHERE r.xact_start IS NOT NULL
   AND h.start_time >= r.xact_start - interval ''5 seconds''
 ORDER BY 1 DESC, 6 DESC
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"pid","value":"","type":"INTEGER","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'lockwait.root_clues';

UPDATE grmp.script_config
   SET script_content   = 'SELECT r.rolname::text AS rolname,
       CASE WHEN r.rolsuper THEN 1 ELSE 0 END AS is_super,
       CASE WHEN r.rolsystemadmin THEN 1 ELSE 0 END AS is_sysadmin,
       CASE WHEN r.rolmonitoradmin THEN 1 ELSE 0 END AS is_monadmin,
       CASE WHEN r.roloperatoradmin THEN 1 ELSE 0 END AS is_opradmin,
       CASE WHEN r.rolauditadmin THEN 1 ELSE 0 END AS is_auditadmin,
       CASE WHEN r.rolreplication THEN 1 ELSE 0 END AS is_replication,
       CASE WHEN has_schema_privilege(current_user, ''dbe_perf'', ''USAGE'') THEN 1 ELSE 0 END AS can_dbe_perf,
       CASE WHEN COALESCE((SELECT CASE WHEN has_schema_privilege(current_user, ''snapshot'', ''USAGE'') THEN 1 ELSE 0 END
                           FROM pg_namespace WHERE nspname = ''snapshot''), 0) = 1 THEN 1 ELSE 0 END AS can_snapshot,
       COALESCE((SELECT string_agg(g.rolname::text, '','' ORDER BY g.rolname)
                   FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid
                  WHERE m.member = r.oid), '''') AS member_of
  FROM pg_roles r
 WHERE r.rolname = current_user;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'login.account_privs';

UPDATE grmp.script_config
   SET script_content   = 'SELECT current_database() AS db, current_user AS usr,
       (SELECT datcompatibility::text FROM pg_database WHERE datname = current_database()) AS compat,
       (SELECT setting FROM pg_settings WHERE name = ''lower_case_table_names'') AS lctn;
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'login.current_db';

UPDATE grmp.script_config
   SET script_content   = 'SELECT sessionid, pid, usename, application_name, state, query, unique_sql_id FROM pg_stat_activity;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'memanalyze.activity';

UPDATE grmp.script_config
   SET script_content   = 'SELECT a.attname::text AS attname
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute a ON a.attrelid = c.oid
WHERE c.relname = ''{{relname}}'' AND n.nspname IN ({{schemas}})
  AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum;
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"relname","value":"","type":"STRING","autoAcquire":false},{"key":"schemas","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'memanalyze.cols_bare';

UPDATE grmp.script_config
   SET script_content   = 'SELECT a.attname::text AS attname
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute a ON a.attrelid = c.oid
WHERE n.nspname = ''{{schema}}'' AND c.relname = ''{{relname}}''
  AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum;
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"schema","value":"","type":"STRING","autoAcquire":false},{"key":"relname","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'memanalyze.cols_qualified';

UPDATE grmp.script_config
   SET script_content   = 'SELECT contextname, sum(totalsize) AS totalsize,
       sum(freesize) AS freesize, sum(usedsize) AS usedsize
FROM (SELECT contextname, totalsize, freesize, usedsize FROM gs_session_memory_detail) t
GROUP BY contextname ORDER BY 4 DESC NULLS LAST
LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'memanalyze.context';

UPDATE grmp.script_config
   SET script_content   = 'SELECT name, setting
FROM pg_settings
WHERE name IN (
  ''max_process_memory'', ''shared_buffers'', ''work_mem'', ''maintenance_work_mem'',
  ''max_connections'', ''enable_memory_limit'', ''memory_tracking_mode'',
  ''use_workload_manager'', ''enable_resource_track'', ''resource_track_level'',
  ''resource_track_cost'', ''resource_track_duration'', ''enable_resource_record'',
  ''enable_dynamic_workload'', ''query_max_mem'', ''query_mem'')
ORDER BY name;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'memanalyze.gucs';

UPDATE grmp.script_config
   SET script_content   = 'SELECT memorytype, memorymbytes FROM gs_total_memory_detail;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'memanalyze.instance';

UPDATE grmp.script_config
   SET script_content   = 'SELECT sessid, init_mem, used_mem, peak_mem FROM dbe_perf.session_memory
ORDER BY peak_mem DESC NULLS LAST LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'memanalyze.session';

UPDATE grmp.script_config
   SET script_content   = 'SELECT sessid, sesstype, contextname, parent, totalsize, usedsize, sess_total
FROM (SELECT sessid, sesstype, contextname, parent, totalsize, usedsize,
             sum(totalsize) OVER (PARTITION BY sessid) AS sess_total,
             row_number() OVER (PARTITION BY sessid ORDER BY totalsize DESC) AS rn
        FROM (SELECT sessid, sesstype, contextname, parent, totalsize, usedsize FROM gs_session_memory_detail) d) t
WHERE rn <= {{per_session}}
ORDER BY sess_total DESC, sessid, totalsize DESC
LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"per_session","value":"","type":"INTEGER","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'memanalyze.session_ctx_top';

UPDATE grmp.script_config
   SET script_content   = 'SELECT unique_query_id AS queryid,
       user_name,
       start_time,
       ROUND(EXTRACT(EPOCH FROM (finish_time - start_time)) * 1000) AS duration_ms,
       used_memory,
       substr(query, 1, 300) AS query
  FROM dbe_perf.statement_history
 WHERE start_time > now() - interval ''1 day''
   AND used_memory > 0
 ORDER BY used_memory DESC
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'memanalyze.sql_mem_history';

UPDATE grmp.script_config
   SET script_content   = 'SELECT unique_sql_id::text AS unique_sql_id, user_name, n_calls,
       sort_count, sort_mem_used, sort_spill_size,
       hash_count, hash_mem_used, hash_spill_size,
       substr(query, 1, 300) AS query
  FROM (SELECT unique_sql_id,
               max(query) AS query,
               sum(n_calls) AS n_calls,
               sum(COALESCE(sort_count, 0)) AS sort_count,
               sum(COALESCE(sort_mem_used, 0)) AS sort_mem_used,
               sum(COALESCE(sort_spill_size, 0)) AS sort_spill_size,
               sum(COALESCE(hash_count, 0)) AS hash_count,
               sum(COALESCE(hash_mem_used, 0)) AS hash_mem_used,
               sum(COALESCE(hash_spill_size, 0)) AS hash_spill_size,
               CASE WHEN count(DISTINCT user_name) = 1 THEN max(user_name) END AS user_name
          FROM (SELECT unique_sql_id, user_name, query, n_calls, sort_count, sort_mem_used, sort_spill_size, hash_count, hash_mem_used, hash_spill_size FROM dbe_perf.statement) s
         GROUP BY unique_sql_id) t
 WHERE sort_mem_used + hash_mem_used + sort_spill_size + hash_spill_size > 0
 ORDER BY (sort_mem_used + hash_mem_used + sort_spill_size + hash_spill_size)::numeric / GREATEST(n_calls, 1) DESC
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'memanalyze.sql_sort_hash';

UPDATE grmp.script_config
   SET script_content   = 'SELECT queryid, plan_node_id, plan_node_name, duration, NULL AS estimate_memory, NULL AS memory_used, max_peak_memory, average_peak_memory, NULL AS spill_size, warning FROM gs_wlm_operator_statistics
ORDER BY max_peak_memory DESC NULLS LAST LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'memanalyze.wlm_operator';

UPDATE grmp.script_config
   SET script_content   = 'SELECT queryid, plan_node_id, plan_node_name, duration, NULL AS estimate_memory, NULL AS memory_used, max_peak_memory, average_peak_memory, NULL AS spill_size, warning FROM gs_wlm_operator_history
ORDER BY max_peak_memory DESC NULLS LAST LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'memanalyze.wlm_operator_hist';

UPDATE grmp.script_config
   SET script_content   = 'SELECT queryid, query, start_time, duration, estimate_memory, NULL AS used_memory, max_peak_memory, average_peak_memory, spill_info FROM gs_wlm_session_statistics
ORDER BY max_peak_memory DESC NULLS LAST LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'memanalyze.wlm_sql';

UPDATE grmp.script_config
   SET script_content   = 'SELECT queryid, query, start_time, duration, estimate_memory, NULL AS used_memory, max_peak_memory, average_peak_memory, spill_info FROM gs_wlm_session_history
ORDER BY max_peak_memory DESC NULLS LAST LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'memanalyze.wlm_sql_hist';

UPDATE grmp.script_config
   SET script_content   = 'SELECT name, setting, COALESCE(unit, '''') AS unit
FROM pg_settings
WHERE name IN (
  ''work_mem'', ''maintenance_work_mem'', ''shared_buffers'',
  ''effective_cache_size'', ''random_page_cost'', ''seq_page_cost'',
  ''cpu_tuple_cost'', ''cpu_index_tuple_cost'', ''cpu_operator_cost'', ''block_size'',
  ''query_dop'',
  ''max_parallel_workers_per_gather'', ''from_collapse_limit'',
  ''join_collapse_limit'', ''geqo_threshold'', ''default_statistics_target'')
ORDER BY name;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'procinfo.key_gucs';

UPDATE grmp.script_config
   SET script_content   = 'SELECT current_database() AS db, current_user AS usr,
       (SELECT string_agg(datname, '', '' ORDER BY datname) FROM pg_database WHERE NOT datistemplate) AS databases;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'procinfo.locate_context';

UPDATE grmp.script_config
   SET script_content   = 'SELECT n.nspname::text AS nspname, CASE WHEN pg_catalog.has_schema_privilege(n.oid, ''USAGE'') THEN 1 ELSE 0 END AS usage
FROM pg_namespace n
WHERE n.nspname = ''{{schema}}'';
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"schema","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'procinfo.locate_schema';

UPDATE grmp.script_config
   SET script_content   = 'SELECT ''proc'' AS kind, n.nspname::text AS nspname, COALESCE(k.pkgname::text, '''') AS pkgname, p.proname::text AS proname
FROM pg_proc p
LEFT JOIN pg_namespace n ON n.oid = p.pronamespace
LEFT JOIN gs_package k ON k.oid = p.propackageid
WHERE lower(p.proname::text) LIKE lower(''%{{name}}%'')
  AND (n.nspname IS NULL OR (n.nspname NOT LIKE ''pg_%'' AND n.nspname NOT LIKE ''dbe_%''
       AND n.nspname NOT IN (''information_schema'', ''pkg_service'', ''pkg_util'', ''sqladvisor'', ''db4ai'',
                             ''snapshot'', ''blockchain'', ''cstore'', ''pmk'', ''coverage'')))
UNION ALL
SELECT ''package'' AS kind, n.nspname::text AS nspname, k.pkgname::text AS pkgname, '''' AS proname
FROM gs_package k
LEFT JOIN pg_namespace n ON n.oid = k.pkgnamespace
WHERE COALESCE(length(''{{package}}''), 0) > 0 AND lower(k.pkgname::text) LIKE lower(''%{{package}}%'')
ORDER BY 1, 2, 3, 4
LIMIT 40;
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"name","value":"","type":"STRING","autoAcquire":false},{"key":"package","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'procinfo.locate_search';

UPDATE grmp.script_config
   SET script_content   = 'SELECT n.nspname::text AS nspname, p.proname::text AS proname, l.lanname::text AS lanname, p.prosrc,
       pg_catalog.pg_get_function_arguments(p.oid) AS args,
       COALESCE(k.pkgname::text, '''') AS package
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
JOIN pg_language l ON l.oid = p.prolang
LEFT JOIN gs_package k ON k.oid = p.propackageid
WHERE p.proname = ''{{name}}''
  AND (''{{schema}}'' IS NULL OR ''{{schema}}'' = '''' OR n.nspname = ''{{schema}}'')
  AND (''{{package}}'' IS NULL OR ''{{package}}'' = '''' OR k.pkgname = ''{{package}}'')
ORDER BY (n.nspname = ''public'') DESC, n.nspname, k.pkgname
LIMIT 5;
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"name","value":"","type":"STRING","autoAcquire":false},{"key":"schema","value":"","type":"STRING","autoAcquire":false},{"key":"package","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'procinfo.proc_def';

UPDATE grmp.script_config
   SET script_content   = 'SELECT owner, name, type, line, text
FROM pg_catalog.adm_source
WHERE lower(name) = lower(''{{name}}'')
  AND lower(type) IN (''procedure'', ''function'', ''package body'')
ORDER BY owner, type, line
LIMIT 20001;
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"name","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'procinfo.source_adm';

UPDATE grmp.script_config
   SET script_content   = 'SELECT schemaname::text AS schemaname, tablename::text AS tablename, attname::text AS attname, n_distinct, null_frac, avg_width, correlation,
       COALESCE(most_common_vals::text, '''') AS most_common_vals,
       COALESCE(most_common_freqs::text, '''') AS most_common_freqs,
       COALESCE(histogram_bounds::text, '''') AS histogram_bounds
FROM pg_stats
WHERE tablename IN ({{names}});
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"names","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'proctune.column_stats';

UPDATE grmp.script_config
   SET script_content   = 'SELECT version() AS version;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'proctune.db_version';

UPDATE grmp.script_config
   SET script_content   = 'SELECT n.nspname::text AS schema_name, t.relname::text AS table_name, i.relname::text AS index_name,
       CASE WHEN ix.indisunique THEN 1 ELSE 0 END AS indisunique,
       CASE WHEN ix.indisprimary THEN 1 ELSE 0 END AS indisprimary,
       pg_get_indexdef(ix.indexrelid) AS index_def
FROM pg_class t
JOIN pg_index ix ON t.oid = ix.indrelid
JOIN pg_class i ON i.oid = ix.indexrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
WHERE t.relname IN ({{names}});
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"names","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'proctune.indexes';

UPDATE grmp.script_config
   SET script_content   = 'SELECT name, setting, COALESCE(unit, '''') AS unit
FROM pg_settings
WHERE name IN (
  ''work_mem'', ''maintenance_work_mem'', ''shared_buffers'',
  ''effective_cache_size'', ''random_page_cost'', ''seq_page_cost'',
  ''cpu_tuple_cost'', ''cpu_index_tuple_cost'', ''cpu_operator_cost'', ''block_size'',
  ''query_dop'',
  ''max_parallel_workers_per_gather'', ''from_collapse_limit'',
  ''join_collapse_limit'', ''geqo_threshold'', ''default_statistics_target'')
ORDER BY name;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'proctune.key_gucs';

UPDATE grmp.script_config
   SET script_content   = 'SELECT current_database() AS db, current_user AS usr,
       (SELECT string_agg(datname, '', '' ORDER BY datname) FROM pg_database WHERE NOT datistemplate) AS databases;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'proctune.locate_context';

UPDATE grmp.script_config
   SET script_content   = 'SELECT n.nspname::text AS nspname, CASE WHEN pg_catalog.has_schema_privilege(n.oid, ''USAGE'') THEN 1 ELSE 0 END AS usage
FROM pg_namespace n
WHERE n.nspname = ''{{schema}}'';
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"schema","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'proctune.locate_schema';

UPDATE grmp.script_config
   SET script_content   = 'SELECT ''proc'' AS kind, n.nspname::text AS nspname, COALESCE(k.pkgname::text, '''') AS pkgname, p.proname::text AS proname
FROM pg_proc p
LEFT JOIN pg_namespace n ON n.oid = p.pronamespace
LEFT JOIN gs_package k ON k.oid = p.propackageid
WHERE lower(p.proname::text) LIKE lower(''%{{name}}%'')
  AND (n.nspname IS NULL OR (n.nspname NOT LIKE ''pg_%'' AND n.nspname NOT LIKE ''dbe_%''
       AND n.nspname NOT IN (''information_schema'', ''pkg_service'', ''pkg_util'', ''sqladvisor'', ''db4ai'',
                             ''snapshot'', ''blockchain'', ''cstore'', ''pmk'', ''coverage'')))
UNION ALL
SELECT ''package'' AS kind, n.nspname::text AS nspname, k.pkgname::text AS pkgname, '''' AS proname
FROM gs_package k
LEFT JOIN pg_namespace n ON n.oid = k.pkgnamespace
WHERE COALESCE(length(''{{package}}''), 0) > 0 AND lower(k.pkgname::text) LIKE lower(''%{{package}}%'')
ORDER BY 1, 2, 3, 4
LIMIT 40;
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"name","value":"","type":"STRING","autoAcquire":false},{"key":"package","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'proctune.locate_search';

UPDATE grmp.script_config
   SET script_content   = 'EXPLAIN (ANALYZE false, BUFFERS false, FORMAT TEXT) {{sql}}
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"sql","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'proctune.plan_text';

UPDATE grmp.script_config
   SET script_content   = 'EXPLAIN (ANALYZE false, BUFFERS false, FORMAT TEXT) {{sql}}
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"sql","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'proctune.plan_text_analyze';

UPDATE grmp.script_config
   SET script_content   = 'SELECT n.nspname::text AS nspname, p.proname::text AS proname, l.lanname::text AS lanname, p.prosrc,
       pg_catalog.pg_get_function_arguments(p.oid) AS args,
       COALESCE(k.pkgname::text, '''') AS package
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
JOIN pg_language l ON l.oid = p.prolang
LEFT JOIN gs_package k ON k.oid = p.propackageid
WHERE p.proname = ''{{name}}''
  AND (''{{schema}}'' IS NULL OR ''{{schema}}'' = '''' OR n.nspname = ''{{schema}}'')
  AND (''{{package}}'' IS NULL OR ''{{package}}'' = '''' OR k.pkgname = ''{{package}}'')
ORDER BY (n.nspname = ''public'') DESC, n.nspname, k.pkgname
LIMIT 5;
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"name","value":"","type":"STRING","autoAcquire":false},{"key":"schema","value":"","type":"STRING","autoAcquire":false},{"key":"package","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'proctune.proc_def';

UPDATE grmp.script_config
   SET script_content   = 'SELECT owner, name, type, line, text
FROM pg_catalog.adm_source
WHERE lower(name) = lower(''{{name}}'')
  AND lower(type) IN (''procedure'', ''function'', ''package body'')
ORDER BY owner, type, line
LIMIT 20001;
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"name","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'proctune.source_adm';

UPDATE grmp.script_config
   SET script_content   = 'SELECT schema_name, query
FROM dbe_perf.statement_history
WHERE unique_query_id = {{sid}}
  AND query NOT LIKE ''/* missing SQL statement%''
ORDER BY start_time DESC
LIMIT 1;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'proctune.sql_from_history';

UPDATE grmp.script_config
   SET script_content   = 'SELECT query, user_name FROM dbe_perf.statement
WHERE unique_sql_id = {{sid}}
  AND query IS NOT NULL
  AND LENGTH(TRIM(query)) > 0
LIMIT 1;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'proctune.sql_from_statement';

UPDATE grmp.script_config
   SET script_content   = 'SELECT n.nspname::text AS nspname, c.relname::text AS relname, c.relpages,
       c.reltuples::bigint AS reltuples,
       pg_relation_size(c.oid) / current_setting(''block_size'')::bigint AS curpages,
       c.relkind::text AS relkind,
       pg_total_relation_size(c.oid) / 1024.0 / 1024.0 AS size_mb
FROM pg_class c
LEFT JOIN pg_namespace n ON c.relnamespace = n.oid
WHERE c.relname IN ({{names}}) AND c.relkind IN (''r'',''v'',''p'',''m'');
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"names","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'proctune.tables';

UPDATE grmp.script_config
   SET script_content   = 'SELECT
  unique_sql_id::text,
  LEFT(REGEXP_REPLACE(query, ''\s+'', '' '', ''g''), 180) AS query,
  n_calls AS calls,
  ROUND((total_elapse_time/NULLIF(n_calls,0))/1000::numeric, 2) AS avg_ms,
  ROUND(total_elapse_time/1000000::numeric, 2) AS total_sec,
  ROUND(cpu_time/1000000::numeric, 2) AS cpu_sec,
  n_returned_rows AS rows,
  user_name
FROM dbe_perf.statement
WHERE (total_elapse_time/NULLIF(n_calls,0))/1000 > {{threshold_ms}}
  AND n_calls > 0 AND last_updated >= CAST(''{{begin_time}}'' AS TIMESTAMP)
ORDER BY total_elapse_time/NULLIF(n_calls,0) DESC
LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"threshold_ms","value":"","type":"INTEGER","autoAcquire":false},{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'slowsql.slow_sql';

UPDATE grmp.script_config
   SET script_content   = 'SELECT schema_name, query
FROM dbe_perf.statement_history
WHERE unique_query_id = {{sid}}
  AND query NOT LIKE ''/* missing SQL statement%''
ORDER BY start_time DESC
LIMIT 1;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqlfetch.from_history';

UPDATE grmp.script_config
   SET script_content   = 'SELECT query, user_name FROM dbe_perf.statement
WHERE unique_sql_id = {{sid}}
  AND query IS NOT NULL
  AND LENGTH(TRIM(query)) > 0
LIMIT 1;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqlfetch.from_statement';

UPDATE grmp.script_config
   SET script_content   = 'SELECT schema_name, query
FROM dbe_perf.statement_history
WHERE unique_query_id = {{sid}}
  AND query NOT LIKE ''/* missing SQL statement%''
ORDER BY start_time DESC
LIMIT 1;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqlreview.from_history';

UPDATE grmp.script_config
   SET script_content   = 'SELECT query, user_name FROM dbe_perf.statement
WHERE unique_sql_id = {{sid}}
  AND query IS NOT NULL
  AND LENGTH(TRIM(query)) > 0
LIMIT 1;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqlreview.from_statement';

UPDATE grmp.script_config
   SET script_content   = 'SELECT
  n.nspname::text                                              AS schema,
  t.relname::text                                              AS "table",
  i.relname::text                                              AS name,
  COALESCE((SELECT array_to_string(array_agg(a.attname::text
                     ORDER BY position(concat('' '', a.attnum::text, '' '') IN concat('' '', ix.indkey::text, '' ''))), '','')
              FROM pg_attribute a
             WHERE a.attrelid = t.oid AND a.attnum > 0
               AND position(concat('' '', a.attnum::text, '' '') IN concat('' '', ix.indkey::text, '' '')) > 0), '''') AS columns,
  CASE WHEN ix.indisunique THEN 1 ELSE 0 END                   AS is_unique,
  CASE WHEN ix.indisprimary THEN 1 ELSE 0 END                  AS is_primary,
  COALESCE(s.idx_scan, 0)                                      AS scans
FROM pg_index ix
JOIN pg_class i     ON i.oid = ix.indexrelid
JOIN pg_class t     ON t.oid = ix.indrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
LEFT JOIN pg_stat_user_indexes s ON s.indexrelid = ix.indexrelid
WHERE n.nspname = ''{{schema}}''
ORDER BY t.relname, i.relname;
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"schema","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqlreview.indexes';

UPDATE grmp.script_config
   SET script_content   = 'SELECT
  n.nspname::text                                              AS schema,
  c.relname::text                                              AS "table",
  CASE WHEN EXISTS (SELECT 1 FROM pg_constraint pk
                    WHERE pk.conrelid = c.oid AND pk.contype = ''p'')
       THEN 1 ELSE 0 END                                       AS has_pk,
  COALESCE((SELECT array_to_string(array_agg(fk.conname::text), '','')
              FROM pg_constraint fk
             WHERE fk.conrelid = c.oid AND fk.contype = ''f''), '''') AS fks,
  COALESCE((SELECT array_to_string(array_agg(a.attname::text ORDER BY a.attnum), '','')
              FROM pg_attribute a
             WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped), '''') AS columns
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = ''r'' AND n.nspname = ''{{schema}}''
ORDER BY c.relname;
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"schema","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqlreview.tables';

UPDATE grmp.script_config
   SET script_content   = 'SELECT unique_sql_id::text, query
FROM dbe_perf.statement
WHERE n_calls > 0 AND query IS NOT NULL AND LENGTH(TRIM(query)) > 0
ORDER BY total_elapse_time DESC
LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqlreview.top_sql';

UPDATE grmp.script_config
   SET script_content   = 'SELECT schemaname::text AS schemaname, tablename::text AS tablename, attname::text AS attname, n_distinct, null_frac, avg_width, correlation,
       COALESCE(most_common_vals::text, '''') AS most_common_vals,
       COALESCE(most_common_freqs::text, '''') AS most_common_freqs,
       COALESCE(histogram_bounds::text, '''') AS histogram_bounds
FROM pg_stats
WHERE tablename IN ({{names}});
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"names","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqltune.column_stats';

UPDATE grmp.script_config
   SET script_content   = 'SELECT n.nspname::text AS schema_name, c.relname::text AS table_name,
       a.attname::text AS attname, format_type(a.atttypid, NULL) AS type_name
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relname IN ({{tables}})
  AND a.attname IN ({{columns}})
  AND a.attnum > 0 AND NOT a.attisdropped
  AND c.relkind IN (''r'',''v'',''p'',''m'')
  AND n.nspname NOT IN (''pg_catalog'',''information_schema'');
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"tables","value":"","type":"STRING","autoAcquire":false},{"key":"columns","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqltune.column_types';

UPDATE grmp.script_config
   SET script_content   = 'SELECT hour, runs, avg_ms, max_ms, plan_sig,
       CASE WHEN prev_sig IS NULL OR prev_sig <> plan_sig THEN query_plan END AS query_plan
  FROM (SELECT hour, runs, avg_ms, max_ms, plan_sig, query_plan,
               lag(plan_sig) OVER (ORDER BY hour) AS prev_sig
          FROM (SELECT to_char(hour, ''YYYY-MM-DD HH24:MI'') AS hour, runs,
                       round(avg_us / 1000.0, 1) AS avg_ms,
                       round(max_us / 1000.0, 1) AS max_ms,
                       CASE WHEN coalesce(query_plan, '''') = '''' THEN NULL
                            ELSE md5(regexp_replace(regexp_replace(query_plan, ''\((cost|actual)[^)]*\)'', '''', ''g''),
                                                    ''[0-9]'', '''', ''g'')) END AS plan_sig,
                       query_plan
                  FROM (SELECT date_trunc(''hour'', start_time) AS hour, query_plan,
                               row_number() OVER (PARTITION BY date_trunc(''hour'', start_time)
                                                  ORDER BY (coalesce(query_plan, '''') = ''''), start_time DESC) AS rn,
                               count(*) OVER (PARTITION BY date_trunc(''hour'', start_time)) AS runs,
                               avg(db_time) OVER (PARTITION BY date_trunc(''hour'', start_time)) AS avg_us,
                               max(db_time) OVER (PARTITION BY date_trunc(''hour'', start_time)) AS max_us
                          FROM dbe_perf.statement_history
                         WHERE unique_query_id = {{sid}}
                           AND start_time >= now() - {{days}} * INTERVAL ''1 day'') r
                 WHERE rn = 1) a) b
 ORDER BY hour;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false},{"key":"days","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqltune.exec_history';

UPDATE grmp.script_config
   SET script_content   = 'SELECT schema_name, query
FROM dbe_perf.statement_history
WHERE unique_query_id = {{sid}}
  AND query NOT LIKE ''/* missing SQL statement%''
ORDER BY start_time DESC
LIMIT 1;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqltune.from_history';

UPDATE grmp.script_config
   SET script_content   = 'SELECT query, user_name FROM dbe_perf.statement
WHERE unique_sql_id = {{sid}}
  AND query IS NOT NULL
  AND LENGTH(TRIM(query)) > 0
LIMIT 1;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqltune.from_statement';

UPDATE grmp.script_config
   SET script_content   = 'SELECT n.nspname::text AS schema_name, t.relname::text AS table_name,
       i.relname::text AS index_name,
       CASE WHEN ix.indisunique THEN 1 ELSE 0 END AS indisunique,
       CASE WHEN ix.indisprimary THEN 1 ELSE 0 END AS indisprimary,
       i.relpages AS index_relpages,
       i.reltuples::bigint AS index_reltuples,
       pg_get_indexdef(ix.indexrelid) AS index_def
FROM pg_class t
JOIN pg_index ix ON t.oid = ix.indrelid
JOIN pg_class i ON i.oid = ix.indexrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
WHERE t.relname IN ({{names}});
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"names","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqltune.indexes';

UPDATE grmp.script_config
   SET script_content   = 'SELECT name, setting, COALESCE(unit, '''') AS unit
FROM pg_settings
WHERE name IN (
  ''work_mem'', ''maintenance_work_mem'', ''shared_buffers'',
  ''effective_cache_size'', ''random_page_cost'', ''seq_page_cost'',
  ''cpu_tuple_cost'', ''cpu_index_tuple_cost'', ''cpu_operator_cost'', ''block_size'',
  ''query_dop'',
  ''max_parallel_workers_per_gather'', ''from_collapse_limit'',
  ''join_collapse_limit'', ''geqo_threshold'', ''default_statistics_target'')
ORDER BY name;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqltune.key_gucs';

UPDATE grmp.script_config
   SET script_content   = 'EXPLAIN (ANALYZE false, BUFFERS false, FORMAT JSON) {{sql}}
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"sql","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqltune.plan_json';

UPDATE grmp.script_config
   SET script_content   = 'EXPLAIN (ANALYZE false, BUFFERS false, FORMAT TEXT) {{sql}}
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"sql","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqltune.plan_text';

UPDATE grmp.script_config
   SET script_content   = 'EXPLAIN (ANALYZE false, BUFFERS false, FORMAT TEXT) {{sql}}
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"sql","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqltune.plan_text_analyze';

UPDATE grmp.script_config
   SET script_content   = 'EXPLAIN (ANALYZE false, BUFFERS false, FORMAT YAML) {{sql}}
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"sql","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqltune.plan_yaml';

UPDATE grmp.script_config
   SET script_content   = 'SELECT sum(n_calls) AS calls,
       round(sum(total_elapse_time) / 1000.0, 1) AS total_ms,
       round(sum(total_elapse_time) / 1000.0 / nullif(sum(n_calls), 0), 1) AS avg_ms,
       round(max(max_elapse_time) / 1000.0, 1) AS max_ms,
       round(min(nullif(min_elapse_time, 0)) / 1000.0, 1) AS min_ms,
       round(sum(cpu_time) / 1000.0, 1) AS cpu_ms,
       round(sum(data_io_time) / 1000.0, 1) AS io_ms,
       sum(n_returned_rows) AS returned_rows
  FROM dbe_perf.statement
 WHERE unique_sql_id = {{sid}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqltune.stat_now';

UPDATE grmp.script_config
   SET script_content   = 'SELECT s.snapshot_id,
       to_char(s.start_ts, ''YYYY-MM-DD HH24:MI:SS'') AS snap_ts,
       sum(t.snap_n_calls) AS calls,
       sum(t.snap_total_elapse_time) AS total_us
  FROM snapshot.snap_summary_statement t
  JOIN snapshot.snapshot s ON s.snapshot_id = t.snapshot_id
 WHERE t.snap_unique_sql_id = {{sid}}
   AND s.start_ts >= now() - {{days}} * INTERVAL ''1 day''
 GROUP BY s.snapshot_id, s.start_ts
 ORDER BY s.snapshot_id;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false},{"key":"days","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqltune.stat_trend';

UPDATE grmp.script_config
   SET script_content   = 'SELECT schemaname::text AS schemaname, relname::text AS relname,
       n_live_tup, n_dead_tup,
       COALESCE(to_char(last_analyze, ''YYYY-MM-DD HH24:MI:SS''), ''never'') AS last_analyze,
       COALESCE(to_char(last_autoanalyze, ''YYYY-MM-DD HH24:MI:SS''), ''never'') AS last_autoanalyze,
       analyze_count, autoanalyze_count
FROM pg_stat_user_tables
WHERE relname IN ({{names}});
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"names","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqltune.stats_freshness';

UPDATE grmp.script_config
   SET script_content   = 'SELECT n.nspname::text AS nspname, c.relname::text AS relname, c.relpages,
       c.reltuples::bigint AS reltuples,
       pg_relation_size(c.oid) / current_setting(''block_size'')::bigint AS curpages,
       c.relkind::text AS relkind,
       pg_total_relation_size(c.oid) / 1024.0 / 1024.0 AS size_mb
FROM pg_class c
LEFT JOIN pg_namespace n ON c.relnamespace = n.oid
WHERE c.relname IN ({{names}}) AND c.relkind IN (''r'',''v'',''p'',''m'');
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"names","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqltune.tables';

UPDATE grmp.script_config
   SET script_content   = 'SELECT version() AS version;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'sqltune.version';

UPDATE grmp.script_config
   SET script_content   = 'SELECT n.nspname::text AS nspname, p.proname::text AS proname, s.calls,
       ROUND(s.total_time::numeric, 2) AS total_ms,
       ROUND(s.self_time::numeric, 2) AS self_ms
FROM pg_stat_user_functions s
JOIN pg_proc p ON p.oid = s.funcid
JOIN pg_namespace n ON n.oid = p.pronamespace
ORDER BY {{order}} NULLS LAST
LIMIT {{limit}};
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"order","value":"","type":"STRING","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'topproc.top_procs';

UPDATE grmp.script_config
   SET script_content   = 'SELECT
  snap_unique_sql_id::text AS unique_sql_id,
  LEFT(REGEXP_REPLACE(COALESCE(NULLIF(REGEXP_REPLACE(max(snap_query), ''^(\s*(--[^\n]*(\n|$)|/\*([^*]|\*+[^*/])*\*+/))+\s*'', ''''), ''''), max(snap_query)),
                     ''\s+'', '' '', ''g''), 80) AS query,
  sum(snap_n_calls) AS calls,
  ROUND(sum(snap_total_elapse_time)/1000000::numeric, 2) AS total_sec,
  ROUND((sum(snap_total_elapse_time)/NULLIF(sum(snap_n_calls),0))/1000::numeric, 2) AS avg_ms,
  sum(snap_n_returned_rows) AS rows,
  ROUND(sum(snap_cpu_time)/1000000::numeric, 2) AS cpu_sec,
  ROUND(sum(snap_data_io_time)/1000000::numeric, 2) AS io_sec,
  json_agg(json_build_array(snap_node_name, snap_user_name, snap_n_calls, snap_total_elapse_time,
                            snap_n_returned_rows, snap_cpu_time, snap_data_io_time))::text AS participant_counters
FROM snapshot.snap_summary_statement
WHERE snapshot_id = {{snap}}
GROUP BY snap_unique_sql_id
HAVING sum(snap_n_calls) > 0
ORDER BY sum(snap_total_elapse_time) DESC
LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"snap","value":"","type":"INTEGER","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'topsql.snap_statement';

UPDATE grmp.script_config
   SET script_content   = 'SELECT
  unique_sql_id::text,
  LEFT(REGEXP_REPLACE(COALESCE(NULLIF(REGEXP_REPLACE(query, ''^(\s*(--[^\n]*(\n|$)|/\*([^*]|\*+[^*/])*\*+/))+\s*'', ''''), ''''), query),
                     ''\s+'', '' '', ''g''), 80) AS query,
  n_calls AS calls,
  ROUND(total_elapse_time/1000000::numeric, 2) AS total_sec,
  ROUND((total_elapse_time/NULLIF(n_calls,0))/1000::numeric, 2) AS avg_ms,
  n_returned_rows AS rows,
  ROUND(cpu_time/1000000::numeric, 2) AS cpu_sec,
  ROUND(data_io_time/1000000::numeric, 2) AS io_sec,
  n_tuples_written AS rows_written,
  user_name, participant_counters
FROM (SELECT unique_sql_id,
             max(query)             AS query,
             sum(n_calls)           AS n_calls,
             sum(total_elapse_time) AS total_elapse_time,
             sum(n_returned_rows)   AS n_returned_rows,
             sum(n_blocks_hit)      AS n_blocks_hit,
             sum(n_blocks_fetched)  AS n_blocks_fetched,
             sum(cpu_time)          AS cpu_time,
             sum(data_io_time)      AS data_io_time,
             sum(n_tuples_inserted + n_tuples_updated + n_tuples_deleted) AS n_tuples_written,
             CASE WHEN count(DISTINCT user_name) = 1 THEN max(user_name) END AS user_name,
             json_agg(json_build_array(node_name, user_name, n_calls, total_elapse_time,
                                       n_returned_rows, cpu_time, data_io_time))::text AS participant_counters
        FROM dbe_perf.statement
       GROUP BY unique_sql_id) s
WHERE n_calls > 0
ORDER BY {{order}}
LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"order","value":"","type":"STRING","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'topsql.top_sql';

UPDATE grmp.script_config
   SET script_content   = 'SELECT name, setting
  FROM pg_settings
 WHERE name LIKE ''autovacuum%'' OR name LIKE ''vacuum_cost%''
 ORDER BY name;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'vacuum.autovac_settings';

UPDATE grmp.script_config
   SET script_content   = 'SELECT pid,
       COALESCE(sessionid,0) AS sessionid,
       EXTRACT(EPOCH FROM (now()-xact_start)) AS xact_age_s,
       COALESCE(query,'''') AS query
  FROM pg_stat_activity
 WHERE query LIKE ''autovacuum:%'';
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'vacuum.autovac_workers';

UPDATE grmp.script_config
   SET script_content   = 'SELECT n.nspname::text AS schema,
       c.relname::text AS "table",
       c.relpages::bigint                       AS relpages,
       (pg_relation_size(c.oid) / 8192)::bigint AS real_pages,
       c.reltuples::bigint                      AS reltuples,
       pg_relation_size(c.oid)::bigint          AS real_bytes,
       (SELECT sum(s.avg_width)
          FROM pg_stats s
         WHERE s.schemaname = n.nspname AND s.tablename = c.relname) AS avg_row_width
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind = ''r''
   AND n.nspname NOT IN (''pg_catalog'',''information_schema'',''snapshot'',''dbe_perf'',
                         ''dbe_pldeveloper'',''cstore'',''pg_toast'')
   AND pg_relation_size(c.oid) > 8192 * 128
 ORDER BY pg_relation_size(c.oid) DESC
 LIMIT {{limit}};
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'vacuum.bloat_estimate';

UPDATE grmp.script_config
   SET script_content   = 'SELECT n.nspname::text AS schema,
       t.relname::text AS "table",
       t.n_live_tup AS n_live_tup,
       t.n_dead_tup AS n_dead_tup,
       c.reltuples AS reltuples,
       pg_total_relation_size(c.oid) AS table_bytes,
       date_part(''epoch'', clock_timestamp() - t.last_autovacuum) AS last_autovacuum_age_s,
       date_part(''epoch'', clock_timestamp() - t.last_vacuum) AS last_vacuum_age_s,
       t.vacuum_count AS vacuum_count,
       t.autovacuum_count AS autovacuum_count,
       t.n_tup_upd AS n_tup_upd,
       t.n_tup_hot_upd AS n_tup_hot_upd,
       t.n_tup_del AS n_tup_del,
       CASE WHEN ''autovacuum_enabled=false'' = ANY(c.reloptions) THEN 0 ELSE 1 END AS autovac_enabled,
       COALESCE(array_to_string(c.reloptions, '',''), '''') AS reloptions
  FROM pg_stat_user_tables t
  JOIN pg_class c ON c.oid = t.relid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname NOT IN (''pg_catalog'',''information_schema'',''snapshot'',''dbe_perf'',''dbe_pldeveloper'',''cstore'')
 ORDER BY t.n_dead_tup DESC
 LIMIT {{limit}};
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'vacuum.dead_tuples';

UPDATE grmp.script_config
   SET script_content   = 'SELECT d.datname,
       (txid_snapshot_xmin(txid_current_snapshot())
        - d.datfrozenxid64::text::numeric)::bigint      AS freeze_age,
       (SELECT setting::numeric FROM pg_settings
         WHERE name = ''autovacuum_freeze_max_age'')::bigint AS max_age,
       (SELECT setting FROM pg_settings
         WHERE name = ''vacuum_freeze_table_age'')         AS freeze_table_age
  FROM pg_database d
 WHERE d.datallowconn
 ORDER BY freeze_age DESC;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'vacuum.freeze_age';

UPDATE grmp.script_config
   SET script_content   = 'SELECT node_name, module, name, value
  FROM gs_get_kernel_info();
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'vacuum.kernel_info';

UPDATE grmp.script_config
   SET script_content   = 'SELECT ''long_xact'' AS source,
       CAST(pid AS text) AS identifier,
       EXTRACT(EPOCH FROM (now()-xact_start)) AS xmin_age_s,
       ''usename='' || COALESCE(usename,'''') || '' state='' || COALESCE(state,'''') ||
         '' query='' || COALESCE(substr(query,1,200),'''') AS detail
  FROM pg_stat_activity
 WHERE xact_start IS NOT NULL
   AND state IN (''active'',''idle in transaction'')
   AND client_port IS NOT NULL
   AND pid <> pg_backend_pid()
UNION ALL
SELECT ''prepared_xact'' AS source,
       gid AS identifier,
       EXTRACT(EPOCH FROM (now()-prepared)) AS xmin_age_s,
       ''owner='' || COALESCE(owner,'''') || '' database='' || COALESCE(database,'''') AS detail
  FROM pg_prepared_xacts
UNION ALL
SELECT ''replication_slot'' AS source,
       slot_name AS identifier,
       CAST(NULL AS double precision) AS xmin_age_s,
       ''xmin='' || COALESCE(CAST(xmin AS text),'''') ||
         '' catalog_xmin='' || COALESCE(CAST(catalog_xmin AS text),'''') ||
         '' active='' || CAST(active AS text) AS detail
  FROM pg_replication_slots
 WHERE xmin IS NOT NULL OR catalog_xmin IS NOT NULL
ORDER BY xmin_age_s DESC NULLS FIRST;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'vacuum.oldest_xmin';

UPDATE grmp.script_config
   SET script_content   = 'WITH cur AS (
    SELECT txid_snapshot_xmin(txid_current_snapshot())::numeric AS xmin_now,
           (SELECT setting::numeric FROM pg_settings
             WHERE name = ''autovacuum_freeze_max_age'') AS max_age
),
units AS (
    SELECT c.oid AS rel_oid,
           c.oid AS part_oid,
           0 AS part_level,
           n.nspname::text AS schema_name,
           c.relname::text AS table_name,
           ''''::text AS partition_name,
           CASE WHEN c.parttype IN (''p'', ''s'') THEN 1 ELSE 0 END AS is_partitioned,
           CASE WHEN t.oid IS NULL
                  OR c.relfrozenxid64::text::numeric <= t.relfrozenxid64::text::numeric
                THEN c.relfrozenxid64::text::numeric
                ELSE t.relfrozenxid64::text::numeric END AS frozen
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
      LEFT JOIN pg_class t ON t.oid = c.reltoastrelid
     WHERE c.relkind IN (''r'', ''m'')
       AND c.relpersistence <> ''g''
    UNION ALL
    SELECT c.oid AS rel_oid,
           p.oid AS part_oid,
           1 AS part_level,
           n.nspname::text AS schema_name,
           c.relname::text AS table_name,
           p.relname::text AS partition_name,
           0 AS is_partitioned,
           CASE WHEN t.oid IS NULL
                  OR p.relfrozenxid64::text::numeric <= t.relfrozenxid64::text::numeric
                THEN p.relfrozenxid64::text::numeric
                ELSE t.relfrozenxid64::text::numeric END AS frozen
      FROM pg_partition p
      JOIN pg_class c ON c.oid = p.parentid
      JOIN pg_namespace n ON n.oid = c.relnamespace
      LEFT JOIN pg_class t ON t.oid = p.reltoastrelid
     WHERE p.parttype = ''p''
       AND c.parttype = ''p''
    UNION ALL
    SELECT c.oid AS rel_oid,
           s.oid AS part_oid,
           2 AS part_level,
           n.nspname::text AS schema_name,
           c.relname::text AS table_name,
           concat(pp.relname::text, ''/'', s.relname::text) AS partition_name,
           0 AS is_partitioned,
           CASE WHEN t.oid IS NULL
                  OR s.relfrozenxid64::text::numeric <= t.relfrozenxid64::text::numeric
                THEN s.relfrozenxid64::text::numeric
                ELSE t.relfrozenxid64::text::numeric END AS frozen
      FROM pg_partition s
      JOIN pg_partition pp ON pp.oid = s.parentid
      JOIN pg_class c ON c.oid = pp.parentid
      JOIN pg_namespace n ON n.oid = c.relnamespace
      LEFT JOIN pg_class t ON t.oid = s.reltoastrelid
     WHERE s.parttype = ''s''
       AND pp.parttype = ''p''
       AND c.parttype = ''s''
),
ranked AS (
    SELECT u.rel_oid, u.part_oid, u.part_level, u.schema_name, u.table_name, u.partition_name,
           u.is_partitioned, cur.xmin_now - u.frozen AS xid_age, cur.max_age
      FROM units u CROSS JOIN cur
     WHERE u.frozen >= 3
     ORDER BY xid_age DESC
     LIMIT {{limit}}
)
SELECT current_database()::text AS db,
       r.schema_name,
       r.table_name,
       r.partition_name,
       r.part_level,
       r.is_partitioned,
       r.xid_age::bigint AS freeze_age,
       r.max_age::bigint AS max_age,
       CASE WHEN r.part_level = 0 THEN pg_relation_size(r.rel_oid)
            ELSE pg_partition_size(r.rel_oid, r.part_oid) END AS table_bytes,
       date_part(''epoch'', clock_timestamp() - st.last_vacuum) AS last_vacuum_age_s,
       date_part(''epoch'', clock_timestamp() - st.last_autovacuum) AS last_autovacuum_age_s,
       COALESCE(array_to_string(c.reloptions, '',''), '''') AS reloptions
  FROM ranked r
  JOIN pg_class c ON c.oid = r.rel_oid
  LEFT JOIN pg_stat_all_tables st ON st.relid = r.rel_oid
 ORDER BY freeze_age DESC;
',
       database_type    = 'appbusiness',
       parameter_config = '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'vacuum.table_freeze_age';

UPDATE grmp.script_config
   SET script_content   = 'SELECT n.node_name AS node,
       gs_txid_oldestxmin()::text AS oldest_xmin,
       n.next_xid::text AS next_xid
  FROM gs_get_next_xid_csn() n;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'vacuum.xid_lag';

UPDATE grmp.script_config
   SET script_content   = 'SELECT r.pid::text AS xact_id,
       r.xmin::text AS xmin,
       (r.xmin::text = gs_txid_oldestxmin()::text) AS is_oldest,
       COALESCE(a1.sessionid, a2.sessionid)::text AS sessionid,
       COALESCE(a1.pid, a2.pid)::text AS pid,
       COALESCE(a1.usename, a2.usename) AS usename,
       COALESCE(a1.application_name, a2.application_name) AS application_name,
       COALESCE(a1.state, a2.state) AS state,
       EXTRACT(EPOCH FROM (now() - COALESCE(a1.xact_start, a2.xact_start))) AS xact_age_s,
       COALESCE(a1.unique_sql_id, a2.unique_sql_id)::text AS unique_sql_id,
       substr(COALESCE(a1.query, a2.query), 1, 200) AS query,
       (COALESCE(a1.client_port, a2.client_port) IS NULL) AS background
  FROM pg_running_xacts r
  LEFT JOIN pg_stat_activity a1 ON a1.sessionid = r.pid
  LEFT JOIN pg_stat_activity a2 ON a1.sessionid IS NULL AND a2.pid = r.pid
 WHERE r.xmin::text <> ''0''
   AND COALESCE(a1.pid, a2.pid, 0) <> pg_backend_pid()
 ORDER BY r.xmin::text::bigint
 LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'vacuum.xmin_holder';

UPDATE grmp.script_config
   SET script_content   = 'WITH b AS (SELECT snap_type AS wait_class, snap_event AS event, sum(snap_wait) AS waits, sum(snap_total_wait_time) AS wt
             FROM snapshot.snap_global_wait_events WHERE snapshot_id={{b}} GROUP BY snap_type, snap_event),
     e AS (SELECT snap_type AS wait_class, snap_event AS event, sum(snap_wait) AS waits, sum(snap_total_wait_time) AS wt
             FROM snapshot.snap_global_wait_events WHERE snapshot_id={{e}} GROUP BY snap_type, snap_event)
SELECT e.wait_class,
       e.event,
       SUM(e.waits-b.waits) AS waits,
       SUM(e.wt-b.wt)       AS wait_us
FROM e JOIN b USING (wait_class, event)
WHERE upper(e.wait_class) NOT IN (''STATUS'',''NONE'')
GROUP BY e.wait_class, e.event
HAVING SUM(e.wt-b.wt) > 0
ORDER BY wait_us DESC LIMIT {{top}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false},{"key":"top","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'waitevent.events';

UPDATE grmp.script_config
   SET script_content   = 'WITH b AS (SELECT snap_stat_name AS stat_name, sum(snap_value) AS v
             FROM snapshot.snap_global_instance_time
            WHERE snapshot_id = {{b}} GROUP BY snap_stat_name),
     e AS (SELECT snap_stat_name AS stat_name, sum(snap_value) AS v
             FROM snapshot.snap_global_instance_time
            WHERE snapshot_id = {{e}} GROUP BY snap_stat_name)
SELECT e.stat_name AS stat_name,
       (e.v - b.v)  AS delta_us
  FROM e JOIN b USING (stat_name)
 ORDER BY delta_us DESC;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'waitevent.instance_time';

UPDATE grmp.script_config
   SET script_content   = 'WITH b AS (SELECT db_name, snap_schemaname, snap_relname,
                  (COALESCE(snap_heap_blks_read,0)+COALESCE(snap_idx_blks_read,0)) AS phys,
                  (COALESCE(snap_heap_blks_hit,0)+COALESCE(snap_idx_blks_hit,0))   AS logi
             FROM snapshot.snap_summary_statio_all_tables WHERE snapshot_id={{b}}),
     e AS (SELECT db_name, snap_schemaname, snap_relname,
                  (COALESCE(snap_heap_blks_read,0)+COALESCE(snap_idx_blks_read,0)) AS phys,
                  (COALESCE(snap_heap_blks_hit,0)+COALESCE(snap_idx_blks_hit,0))   AS logi
             FROM snapshot.snap_summary_statio_all_tables WHERE snapshot_id={{e}})
SELECT e.snap_relname,
       (e.phys - COALESCE(b.phys, 0)) AS phys_read,
       (e.logi - COALESCE(b.logi, 0)) AS logical_read
FROM e LEFT JOIN b USING (db_name, snap_schemaname, snap_relname)
WHERE (e.phys - COALESCE(b.phys, 0)) > 0
ORDER BY phys_read DESC LIMIT {{top}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false},{"key":"top","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.cache';

UPDATE grmp.script_config
   SET script_content   = 'WITH b AS (SELECT snap_node_name, snap_checkpoints_timed AS timed, snap_checkpoints_req AS req
             FROM snapshot.snap_global_bgwriter_stat WHERE snapshot_id={{b}}),
     e AS (SELECT snap_node_name, snap_checkpoints_timed AS timed, snap_checkpoints_req AS req
             FROM snapshot.snap_global_bgwriter_stat WHERE snapshot_id={{e}})
SELECT COALESCE(SUM(e.timed-b.timed),0) AS checkpoints_timed,
       COALESCE(SUM(e.req-b.req),0)     AS checkpoints_req
FROM e JOIN b USING (snap_node_name);
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.checkpoint';

UPDATE grmp.script_config
   SET script_content   = 'WITH b AS (SELECT snap_datname, snap_xact_commit, snap_xact_rollback, snap_deadlocks,
                  snap_temp_bytes, snap_blks_hit, snap_blks_read
             FROM snapshot.snap_summary_stat_database WHERE snapshot_id={{b}}),
     e AS (SELECT snap_datname, snap_xact_commit, snap_xact_rollback, snap_deadlocks,
                  snap_temp_bytes, snap_blks_hit, snap_blks_read
             FROM snapshot.snap_summary_stat_database WHERE snapshot_id={{e}})
SELECT COALESCE(SUM(e.snap_xact_commit - COALESCE(b.snap_xact_commit, 0)),0)     AS xact_commit,
       COALESCE(SUM(e.snap_xact_rollback - COALESCE(b.snap_xact_rollback, 0)),0) AS xact_rollback,
       COALESCE(SUM(e.snap_deadlocks - COALESCE(b.snap_deadlocks, 0)),0)         AS deadlocks,
       COALESCE(SUM(e.snap_temp_bytes - COALESCE(b.snap_temp_bytes, 0)),0)       AS temp_bytes,
       COALESCE(SUM(e.snap_blks_hit - COALESCE(b.snap_blks_hit, 0)),0)           AS blks_hit,
       COALESCE(SUM(e.snap_blks_read - COALESCE(b.snap_blks_read, 0)),0)         AS blks_read
FROM e LEFT JOIN b USING (snap_datname);
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.db_stat';

UPDATE grmp.script_config
   SET script_content   = 'WITH b AS (SELECT snap_datname, snap_xact_commit, snap_blks_read, snap_blks_hit
             FROM snapshot.snap_summary_stat_database WHERE snapshot_id={{b}}),
     e AS (SELECT snap_datname, snap_xact_commit, snap_blks_read, snap_blks_hit
             FROM snapshot.snap_summary_stat_database WHERE snapshot_id={{e}})
SELECT COALESCE(SUM(e.snap_xact_commit - COALESCE(b.snap_xact_commit, 0)),0) AS xact_commit,
       COALESCE(SUM(e.snap_blks_read - COALESCE(b.snap_blks_read, 0)),0)     AS blks_read,
       COALESCE(SUM(e.snap_blks_hit - COALESCE(b.snap_blks_hit, 0)),0)       AS blks_hit
FROM e LEFT JOIN b USING (snap_datname);
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.db_summary';

UPDATE grmp.script_config
   SET script_content   = 'WITH b AS (SELECT snap_filenum, snap_dbid, snap_spcid, snap_phyrds AS reads, snap_phywrts AS writes
             FROM snapshot.snap_summary_file_iostat WHERE snapshot_id={{b}}),
     e AS (SELECT snap_filenum, snap_dbid, snap_spcid, snap_phyrds AS reads, snap_phywrts AS writes
             FROM snapshot.snap_summary_file_iostat WHERE snapshot_id={{e}})
SELECT (''db''||e.snap_dbid||''/spc''||e.snap_spcid||''/f''||e.snap_filenum) AS filename,
       (e.reads  - COALESCE(b.reads,  0)) AS reads,
       (e.writes - COALESCE(b.writes, 0)) AS writes
FROM e LEFT JOIN b USING (snap_filenum, snap_dbid, snap_spcid)
WHERE (e.reads  - COALESCE(b.reads,  0)) > 0
   OR (e.writes - COALESCE(b.writes, 0)) > 0
ORDER BY reads DESC LIMIT {{top}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false},{"key":"top","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.file_io';

UPDATE grmp.script_config
   SET script_content   = 'WITH b AS (SELECT snap_unique_sql_id AS sid, sum(snap_total_elapse_time) AS t, sum(snap_cpu_time) AS c
             FROM snapshot.snap_summary_statement WHERE snapshot_id={{b}} GROUP BY snap_unique_sql_id),
     e AS (SELECT snap_unique_sql_id AS sid, sum(snap_total_elapse_time) AS t, sum(snap_cpu_time) AS c
             FROM snapshot.snap_summary_statement WHERE snapshot_id={{e}} GROUP BY snap_unique_sql_id)
SELECT COALESCE(SUM(e.t-b.t),0)  AS db_time_us,
       COALESCE(SUM(e.c-b.c),0)  AS cpu_time_us
FROM e JOIN b USING (sid);
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.load_profile';

UPDATE grmp.script_config
   SET script_content   = 'SELECT generate_wdr_report({{begin}}, {{end}}, ''all'', ''{{scope}}'', ''{{node}}'') AS report_line;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"begin","value":"","type":"INTEGER","autoAcquire":false},{"key":"end","value":"","type":"INTEGER","autoAcquire":false},{"key":"scope","value":"","type":"STRING","autoAcquire":false},{"key":"node","value":"","type":"STRING","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.native_report';

UPDATE grmp.script_config
   SET script_content   = 'SHOW pgxc_node_name;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.node_name';

UPDATE grmp.script_config
   SET script_content   = 'SELECT to_char(start_time, ''YYYY-MM-DD HH24:MI:SS'') AS start_time,
       round(db_time / 1000.0, 1) AS db_time_ms,
       n_returned_rows,
       query_plan
  FROM dbe_perf.statement_history
 WHERE unique_query_id = {{sid}}
   AND start_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
   AND start_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
   AND length(query_plan) > 0
 ORDER BY start_time DESC
 LIMIT 1;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false},{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.plan_in_window';

UPDATE grmp.script_config
   SET script_content   = 'SELECT COALESCE(SUM(e.snap_phywrts - b.snap_phywrts), 0) AS writes,
       COALESCE(SUM(e.snap_phyblkwrt - b.snap_phyblkwrt), 0) AS blocks
  FROM snapshot.snap_global_file_redo_iostat e
  JOIN snapshot.snap_global_file_redo_iostat b
    ON b.snapshot_id = {{b}} AND b.snap_node_name = e.snap_node_name
 WHERE e.snapshot_id = {{e}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.redo_io';

UPDATE grmp.script_config
   SET script_content   = 'SELECT COALESCE(SUM(phywrts), 0) AS writes,
       COALESCE(SUM(phyblkwrt), 0) AS blocks
  FROM dbe_perf.file_redo_iostat;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.redo_io_live';

UPDATE grmp.script_config
   SET script_content   = 'SELECT snapshot_id,
       to_char(start_ts,''YYYY-MM-DD HH24:MI:SS'') AS start_ts,
       to_char(end_ts,''YYYY-MM-DD HH24:MI:SS'')   AS end_ts,
       round(EXTRACT(EPOCH FROM (end_ts-start_ts))/60)::bigint AS dur_min
FROM snapshot.snapshot ORDER BY snapshot_id DESC LIMIT {{limit}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.snapshots';

UPDATE grmp.script_config
   SET script_content   = 'SELECT schema, "table", is_toast, ins, upd, del
  FROM (SELECT COALESCE(pn.nspname, e.snap_schemaname) AS schema,
               COALESCE(pc.relname, e.snap_relname) AS "table",
               (e.snap_schemaname = ''pg_toast'') AS is_toast,
               SUM(e.snap_n_tup_ins - COALESCE(b.snap_n_tup_ins, 0)) AS ins,
               SUM(e.snap_n_tup_upd - COALESCE(b.snap_n_tup_upd, 0)) AS upd,
               SUM(e.snap_n_tup_del - COALESCE(b.snap_n_tup_del, 0)) AS del
          FROM snapshot.snap_global_stat_all_tables e
          LEFT JOIN snapshot.snap_global_stat_all_tables b
            ON b.snapshot_id = {{b}} AND b.snap_relid = e.snap_relid
           AND b.db_name = e.db_name AND b.snap_node_name = e.snap_node_name
          LEFT JOIN pg_class pc ON e.snap_schemaname = ''pg_toast'' AND pc.reltoastrelid = e.snap_relid
          LEFT JOIN pg_namespace pn ON pn.oid = pc.relnamespace
         WHERE e.snapshot_id = {{e}}
         GROUP BY 1, 2, 3) t
 WHERE schema NOT IN (''pg_catalog'',''information_schema'',''snapshot'',''dbe_perf'',''dbe_pldeveloper'',''cstore'',''pg_toast'')
   AND ins + upd + del > 0
 ORDER BY ins + upd + del DESC
 LIMIT {{top}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false},{"key":"top","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.table_writes';

UPDATE grmp.script_config
   SET script_content   = 'WITH endpoints AS (
  SELECT snap_unique_sql_id AS sid, snap_node_name, snap_user_name,
         count(CASE WHEN snapshot_id={{b}} THEN 1 END) AS nb,
         count(CASE WHEN snapshot_id={{e}} THEN 1 END) AS ne,
         max(CASE WHEN snapshot_id={{e}} THEN snap_query END) AS query,
         max(CASE WHEN snapshot_id={{e}} THEN snap_total_elapse_time END) AS end_elapsed,
         max(CASE WHEN snapshot_id={{e}} THEN snap_n_calls END) -
           max(CASE WHEN snapshot_id={{b}} THEN snap_n_calls END) AS calls,
         max(CASE WHEN snapshot_id={{e}} THEN snap_total_elapse_time END) -
           max(CASE WHEN snapshot_id={{b}} THEN snap_total_elapse_time END) AS elapsed,
         max(CASE WHEN snapshot_id={{e}} THEN snap_cpu_time END) -
           max(CASE WHEN snapshot_id={{b}} THEN snap_cpu_time END) AS cpu,
         max(CASE WHEN snapshot_id={{e}} THEN snap_sort_spill_size END) -
           max(CASE WHEN snapshot_id={{b}} THEN snap_sort_spill_size END) AS sort_kb,
         max(CASE WHEN snapshot_id={{e}} THEN snap_hash_spill_size END) -
           max(CASE WHEN snapshot_id={{b}} THEN snap_hash_spill_size END) AS hash_kb,
         max(CASE WHEN snapshot_id={{e}} THEN snap_n_blocks_fetched END) -
           max(CASE WHEN snapshot_id={{b}} THEN snap_n_blocks_fetched END) AS fetched,
         max(CASE WHEN snapshot_id={{e}} THEN snap_n_blocks_hit END) -
           max(CASE WHEN snapshot_id={{b}} THEN snap_n_blocks_hit END) AS hit
    FROM snapshot.snap_summary_statement
   WHERE snapshot_id IN ({{b}}, {{e}})
   GROUP BY snap_unique_sql_id, snap_node_name, snap_user_name
), checked AS (
  SELECT *, nb=1 AND ne=1 AND snap_node_name IS NOT NULL AND snap_user_name IS NOT NULL AS paired,
         coalesce(calls<0,false) OR coalesce(elapsed<0,false) OR coalesce(cpu<0,false)
         OR coalesce(sort_kb<0,false) OR coalesce(hash_kb<0,false)
         OR coalesce(fetched<0,false) OR coalesce(hit<0,false) AS decreased
    FROM endpoints
), totals AS (
  SELECT sid, max(query) AS query,
         count(CASE WHEN nb>0 THEN 1 END) AS begin_groups,
         count(CASE WHEN ne>0 THEN 1 END) AS end_groups,
         count(CASE WHEN paired THEN 1 END) AS paired_groups,
         bool_and(paired) AS complete, bool_or(decreased) AS decreased,
         CASE WHEN bool_and(ne=0 OR (ne=1 AND end_elapsed IS NOT NULL)) THEN sum(end_elapsed) END AS end_elapsed_us,
         CASE WHEN bool_and(paired AND NOT decreased AND calls IS NOT NULL) THEN sum(calls) END AS calls,
         CASE WHEN bool_and(paired AND NOT decreased AND elapsed IS NOT NULL) THEN sum(elapsed) END AS elapsed_us,
         CASE WHEN bool_and(paired AND NOT decreased AND cpu IS NOT NULL) THEN sum(cpu) END AS cpu_us,
         CASE WHEN bool_and(paired AND NOT decreased AND sort_kb IS NOT NULL AND hash_kb IS NOT NULL)
              THEN sum(sort_kb + hash_kb) END AS spill_kb,
         CASE WHEN bool_and(paired AND NOT decreased AND coalesce(fetched>=hit,false))
              THEN sum(fetched - hit) END AS phys_blocks
    FROM checked GROUP BY sid
), ranked AS (
  SELECT *, CASE WHEN begin_groups=0 THEN ''end_only'' WHEN NOT complete THEN ''partial_endpoints''
                 WHEN decreased THEN ''counter_decreased'' WHEN elapsed_us IS NULL THEN ''missing_elapsed''
                 ELSE ''measured'' END AS window_status,
         row_number() OVER (PARTITION BY (elapsed_us IS NULL) ORDER BY elapsed_us DESC NULLS LAST, sid) AS position
    FROM totals WHERE end_groups>0 AND (elapsed_us IS NULL OR elapsed_us>0)
)
SELECT sid, query, calls, elapsed_us, cpu_us, spill_kb, phys_blocks, window_status,
       begin_groups, end_groups, paired_groups, end_elapsed_us
  FROM ranked WHERE position<={{top}}
 ORDER BY elapsed_us DESC NULLS LAST, sid;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false},{"key":"top","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.top_sql';

UPDATE grmp.script_config
   SET script_content   = 'WITH b AS (SELECT snap_type AS wait_class, snap_event AS event, sum(snap_wait) AS waits, sum(snap_total_wait_time) AS wt
             FROM snapshot.snap_global_wait_events WHERE snapshot_id={{b}} GROUP BY snap_type, snap_event),
     e AS (SELECT snap_type AS wait_class, snap_event AS event, sum(snap_wait) AS waits, sum(snap_total_wait_time) AS wt
             FROM snapshot.snap_global_wait_events WHERE snapshot_id={{e}} GROUP BY snap_type, snap_event)
SELECT e.wait_class,
       SUM(e.waits-b.waits) AS waits,
       SUM(e.wt-b.wt)       AS wait_us
FROM e JOIN b USING (wait_class, event)
WHERE upper(e.wait_class) NOT IN (''STATUS'',''NONE'')
GROUP BY e.wait_class
HAVING SUM(e.wt-b.wt) > 0
ORDER BY wait_us DESC LIMIT {{top}};
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false},{"key":"top","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.waits';

UPDATE grmp.script_config
   SET script_content   = 'SHOW enable_wdr_snapshot;
',
       database_type    = 'postgres',
       parameter_config = '[]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.wdr_enabled';

UPDATE grmp.script_config
   SET script_content   = 'SELECT to_char(b.start_ts,''YYYY-MM-DD HH24:MI'') AS b_start,
       to_char(e.start_ts,''YYYY-MM-DD HH24:MI'') AS e_start,
       round(EXTRACT(EPOCH FROM (e.start_ts-b.start_ts))/60)::bigint AS dur
FROM (SELECT start_ts FROM snapshot.snapshot WHERE snapshot_id={{begin}}) b,
     (SELECT start_ts FROM snapshot.snapshot WHERE snapshot_id={{end}}) e;
',
       database_type    = 'postgres',
       parameter_config = '[{"key":"begin","value":"","type":"INTEGER","autoAcquire":false},{"key":"end","value":"","type":"INTEGER","autoAcquire":false}]',
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.window';

-- =====================================================================
-- 二、补登记(只执行部署自检报「缺」的那几条;按脚本名找)
-- =====================================================================

-- [adhoc.activity]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.activity', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT datid, datname, pid, sessionid, usesysid, usename, application_name, client_addr, client_hostname,
       client_port, backend_start, xact_start, query_start, state_change, waiting, enqueue, state,
       resource_pool, query_id, query, connection_info, unique_sql_id, trace_id
  FROM pg_stat_activity
 ORDER BY backend_start, pid
 LIMIT {{limit}}
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.asp_window]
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

-- [adhoc.bgwriter]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.bgwriter', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT checkpoints_timed, checkpoints_req, checkpoint_write_time, checkpoint_sync_time, buffers_checkpoint,
       buffers_clean, maxwritten_clean, buffers_backend, buffers_backend_fsync, buffers_alloc, stats_reset
  FROM pg_stat_bgwriter
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.database]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.database', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT datid, datname, numbackends, xact_commit, xact_rollback, blks_read, blks_hit, tup_returned, tup_fetched,
       tup_inserted, tup_updated, tup_deleted, conflicts, temp_files, temp_bytes, deadlocks, blk_read_time,
       blk_write_time, stats_reset
  FROM pg_stat_database
 ORDER BY datname
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.db_conflicts]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.db_conflicts', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT datid, datname, confl_tablespace, confl_lock, confl_snapshot, confl_bufferpin, confl_deadlock
  FROM pg_stat_database_conflicts
 ORDER BY datname
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.locks]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.locks', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT locktype, database, relation, page, tuple, bucket, virtualxid, transactionid, classid, objid, objsubid,
       virtualtransaction, pid, sessionid, mode, granted, fastpath, locktag, global_sessionid
  FROM pg_locks
 ORDER BY granted, pid, locktype
 LIMIT {{limit}}
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.prepared_xacts]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.prepared_xacts', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT transaction, gid, prepared, owner, database
  FROM pg_prepared_xacts
 ORDER BY prepared
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.repl_slots]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.repl_slots', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT slot_name, plugin, slot_type, datoid, database, active, xmin, catalog_xmin, restart_lsn, dummy_standby,
       confirmed_flush
  FROM pg_replication_slots
 ORDER BY slot_name
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.replication]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.replication', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT pid, usesysid, usename, application_name, client_addr, client_hostname, client_port, backend_start,
       state, sender_sent_location, receiver_write_location, receiver_flush_location, receiver_replay_location,
       sync_priority, sync_state
  FROM pg_stat_replication
 ORDER BY application_name, pid
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.session_memory]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.session_memory', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT sessid, sesstype, sum(totalsize) AS total_size, sum(freesize) AS free_size, sum(usedsize) AS used_size,
       count(*) AS context_count
  FROM gs_session_memory_detail
 GROUP BY sessid, sesstype
 ORDER BY sum(totalsize) DESC, sessid
 LIMIT {{limit}}
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.settings]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.settings', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT name, setting, unit, category, short_desc, extra_desc, context, vartype, source, min_val, max_val,
       enumvals, boot_val, reset_val, sourcefile, sourceline
  FROM pg_settings
 ORDER BY name
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.statio_tables]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.statio_tables', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT relid::bigint AS relid, schemaname::text AS schemaname, relname::text AS relname, heap_blks_read,
       heap_blks_hit, idx_blks_read, idx_blks_hit, toast_blks_read, toast_blks_hit, tidx_blks_read, tidx_blks_hit
  FROM pg_statio_user_tables
 ORDER BY heap_blks_read DESC, relid
 LIMIT {{limit}}
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.stmt_history_window]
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

-- [adhoc.table_sizes]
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

-- [adhoc.thread_wait]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.thread_wait', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT node_name, db_name, thread_name, query_id, tid, sessionid, lwtid, psessionid, tlevel, smpid,
       wait_status, wait_event, locktag, lockmode, block_sessionid, global_sessionid
  FROM pg_thread_wait_status
 ORDER BY CASE WHEN wait_status = ''none'' THEN 1 ELSE 0 END, sessionid, tid
 LIMIT {{limit}}
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.user_functions]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.user_functions', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT funcid::bigint AS funcid, schemaname::text AS schemaname, funcname::text AS funcname, calls, total_time,
       self_time
  FROM pg_stat_user_functions
 ORDER BY total_time DESC, funcid
 LIMIT {{limit}}
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.user_indexes]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.user_indexes', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT relid::bigint AS relid, indexrelid::bigint AS indexrelid, schemaname::text AS schemaname,
       relname::text AS relname, indexrelname::text AS indexrelname, idx_scan, idx_tup_read, idx_tup_fetch
  FROM pg_stat_user_indexes
 ORDER BY schemaname, relname, indexrelname
 LIMIT {{limit}}
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [adhoc.user_tables]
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

-- [adhoc.wlm_sessions]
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

-- [adhoc.xact_tables]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'adhoc.xact_tables', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT relid::bigint AS relid, schemaname::text AS schemaname, relname::text AS relname, seq_scan, seq_tup_read,
       idx_scan, idx_tup_fetch, n_tup_ins, n_tup_upd, n_tup_del, n_tup_hot_upd
  FROM pg_stat_xact_user_tables
 ORDER BY relid
 LIMIT {{limit}}
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [change.config_diff]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'change.config_diff', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT COALESCE(e.snap_name, b.snap_name)::text AS param_name,
       COALESCE(b.snap_setting, ''<absent>'')::text AS old_val,
       COALESCE(e.snap_setting, ''<absent>'')::text AS new_val,
       COALESCE(e.snap_unit, b.snap_unit, '''')::text AS unit,
       COALESCE(e.snap_context, b.snap_context, '''')::text AS context
  FROM (SELECT snap_node_name, snap_name, snap_setting, snap_unit, snap_context FROM snapshot.snap_global_config_settings WHERE snapshot_id = {{begin_snap}}) b
  FULL OUTER JOIN (SELECT snap_node_name, snap_name, snap_setting, snap_unit, snap_context FROM snapshot.snap_global_config_settings WHERE snapshot_id = {{end_snap}}) e
    ON b.snap_name = e.snap_name AND b.snap_node_name IS NOT DISTINCT FROM e.snap_node_name
 WHERE b.snap_setting IS DISTINCT FROM e.snap_setting
   AND EXISTS (SELECT 1 FROM snapshot.snap_global_config_settings WHERE snapshot_id = {{begin_snap}})
   AND EXISTS (SELECT 1 FROM snapshot.snap_global_config_settings WHERE snapshot_id = {{end_snap}})
 ORDER BY param_name
 LIMIT 200;
', '[{"key":"begin_snap","value":"","type":"INTEGER","autoAcquire":false},{"key":"end_snap","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [change.recent_ddl]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'change.recent_ddl', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT o.object_type::text AS object_type,
       COALESCE(n1.nspname::text, n2.nspname::text, n3.nspname::text, ''-'') AS schema_name,
       COALESCE(c.relname::text, p.proname::text, pkg.pkgname::text, o.object_oid::text) AS object_name,
       COALESCE(r.rolname::text, ''-'') AS creator,
       COALESCE(to_char(o.ctime, ''YYYY-MM-DD HH24:MI:SS''), '''') AS ctime,
       COALESCE(to_char(o.mtime, ''YYYY-MM-DD HH24:MI:SS''), '''') AS mtime,
       CASE WHEN ix.indisprimary THEN 1 WHEN NOT ix.indisprimary THEN 0 END AS is_primary
  FROM pg_catalog.pg_object o
  LEFT JOIN pg_class c ON c.oid = o.object_oid AND o.object_type NOT IN (''P'', ''S'', ''B'')
  LEFT JOIN pg_catalog.pg_index ix ON o.object_type = ''i'' AND ix.indexrelid = c.oid
  LEFT JOIN pg_namespace n1 ON n1.oid = c.relnamespace
  LEFT JOIN pg_proc p ON p.oid = o.object_oid AND o.object_type = ''P''
  LEFT JOIN pg_namespace n2 ON n2.oid = p.pronamespace
  LEFT JOIN pg_catalog.gs_package pkg ON pkg.oid = o.object_oid AND o.object_type IN (''S'', ''B'')
  LEFT JOIN pg_namespace n3 ON n3.oid = pkg.pkgnamespace
  LEFT JOIN pg_roles r ON r.oid = o.creator
 WHERE (o.ctime >= clock_timestamp() - (interval ''1 hour'' * {{hours}}) OR o.mtime >= clock_timestamp() - (interval ''1 hour'' * {{hours}}))
   AND COALESCE(n1.nspname::text, n2.nspname::text, n3.nspname::text, ''<unknown>'') NOT IN (''pg_catalog'',''information_schema'',''dbe_perf'',''snapshot'',''sys'',''pkg_service'',''cstore'',''db4ai'',''dbe_pldebugger'',''dbe_pldeveloper'',''pkg_util'',''blockchain'',''sqladvisor'',''dbe_sql_util'',''dolphin_catalog'',''performance_schema'')
   AND COALESCE(n1.nspname::text, n2.nspname::text, n3.nspname::text, ''<unknown>'') NOT LIKE ''pg_toast%''
   AND NOT EXISTS (
         SELECT 1 FROM pg_depend dep
          WHERE dep.objid = o.object_oid AND dep.deptype = ''e''
            AND dep.classid = CASE WHEN o.object_type = ''P'' THEN ''pg_catalog.pg_proc''::regclass
                                   WHEN o.object_type IN (''S'',''B'') THEN ''pg_catalog.gs_package''::regclass
                                   ELSE ''pg_catalog.pg_class''::regclass END
            AND dep.refclassid = ''pg_catalog.pg_extension''::regclass)
 ORDER BY GREATEST(COALESCE(o.mtime, o.ctime), COALESCE(o.ctime, o.mtime)) DESC
 LIMIT {{limit}};
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"hours","value":"","type":"INTEGER","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [change.recent_stats]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'change.recent_stats', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT s.schemaname::text AS schema_name,
       s.relname::text AS table_name,
       pg_total_relation_size(s.relid)::bigint AS total_bytes,
       COALESCE(s.n_live_tup, 0)::bigint AS n_live_tup,
       COALESCE(s.n_dead_tup, 0)::bigint AS n_dead_tup,
       COALESCE(to_char(s.last_analyze, ''YYYY-MM-DD HH24:MI:SS''), '''') AS last_analyze,
       COALESCE(to_char(s.last_autoanalyze, ''YYYY-MM-DD HH24:MI:SS''), '''') AS last_autoanalyze,
       COALESCE(to_char(s.last_vacuum, ''YYYY-MM-DD HH24:MI:SS''), '''') AS last_vacuum,
       COALESCE(to_char(s.last_autovacuum, ''YYYY-MM-DD HH24:MI:SS''), '''') AS last_autovacuum
  FROM pg_stat_user_tables s
 WHERE GREATEST(
         COALESCE(s.last_analyze, ''1970-01-01''::timestamptz),
         COALESCE(s.last_autoanalyze, ''1970-01-01''::timestamptz),
         COALESCE(s.last_vacuum, ''1970-01-01''::timestamptz),
         COALESCE(s.last_autovacuum, ''1970-01-01''::timestamptz)
       ) >= clock_timestamp() - (interval ''1 hour'' * {{hours}})
 ORDER BY GREATEST(
         COALESCE(s.last_analyze, ''1970-01-01''::timestamptz),
         COALESCE(s.last_autoanalyze, ''1970-01-01''::timestamptz),
         COALESCE(s.last_vacuum, ''1970-01-01''::timestamptz),
         COALESCE(s.last_autovacuum, ''1970-01-01''::timestamptz)
       ) DESC
 LIMIT {{limit}};
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"hours","value":"","type":"INTEGER","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [config.db_role_settings]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'config.db_role_settings', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT CASE WHEN s.setdatabase = 0 THEN '''' ELSE COALESCE(d.datname::text, '''') END AS db_name,
       CASE WHEN s.setrole = 0 THEN '''' ELSE pg_get_userbyid(s.setrole)::text END AS role_name,
       CASE WHEN s.setdatabase = 0 THEN 0 ELSE 1 END AS per_db,
       CASE WHEN s.setrole = 0 THEN 0 ELSE 1 END AS per_role,
       s.cfg AS setting
  FROM (SELECT setdatabase, setrole, unnest(setconfig) AS cfg
          FROM pg_db_role_setting) s
  LEFT JOIN pg_database d ON d.oid = s.setdatabase
 ORDER BY per_db, per_role, db_name, role_name, setting
 LIMIT 500;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [config.settings]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'config.settings', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT name,
       COALESCE(setting,'''')    AS setting,
       COALESCE(unit,'''')       AS unit,
       COALESCE(vartype,'''')    AS vartype,
       COALESCE(boot_val,'''')   AS boot_val,
       COALESCE(reset_val,'''')  AS reset_val,
       COALESCE(context,'''')    AS context,
       COALESCE(source,'''')     AS source,
       COALESCE(min_val,'''')    AS min_val,
       COALESCE(max_val,'''')    AS max_val,
       COALESCE(enumvals::text,'''') AS enumvals,
       COALESCE(category,'''')   AS category,
       COALESCE(short_desc,'''') AS short_desc
  FROM pg_settings
 ORDER BY name;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [diag.asp_app_series]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'diag.asp_app_series', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH s AS (
  SELECT a.sampleid, a.sample_time, a.databaseid, a.client_port,
         COALESCE(a.application_name, '''') AS app_name
    FROM gs_asp a
   WHERE a.sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
     AND a.sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
), m AS (
  SELECT date_trunc(''minute'', s.sample_time) AS minute_ts, count(DISTINCT s.sampleid) AS points
    FROM s
   GROUP BY date_trunc(''minute'', s.sample_time)
), g AS (
  SELECT date_trunc(''minute'', s.sample_time) AS minute_ts, s.app_name, count(*) AS cnt
    FROM s
   WHERE s.client_port IS NOT NULL
     AND (''{{datname}}'' IS NULL OR ''{{datname}}'' = ''''
          OR s.databaseid = (SELECT d.oid FROM pg_database d WHERE d.datname = ''{{datname}}''))
   GROUP BY date_trunc(''minute'', s.sample_time), s.app_name
)
SELECT to_char(m.minute_ts, ''YYYY-MM-DD HH24:MI:SS'') AS minute_ts,
       COALESCE(g.app_name, '''') AS app_name,
       COALESCE(g.cnt, 0) AS sample_rows,
       m.points AS sample_points,
       round(COALESCE(g.cnt, 0) * 1.0 / m.points, 2) AS avg_active
  FROM m
  LEFT JOIN g ON g.minute_ts = m.minute_ts
 ORDER BY m.minute_ts, COALESCE(g.cnt, 0) DESC, COALESCE(g.app_name, '''')
 LIMIT {{limit}};
', '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"datname","value":"","type":"STRING","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [diag.asp_sql_series]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'diag.asp_sql_series', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT to_char(m.minute_ts, ''YYYY-MM-DD HH24:MI:SS'') AS minute_ts,
       COALESCE(g.unique_query_id, 0) AS sql_id,
       COALESCE(g.cnt, 0) AS sample_rows,
       m.points AS sample_points,
       round(COALESCE(g.cnt, 0) * 1.0 / m.points, 2) AS avg_active,
       COALESCE(g.query_sample, '''') AS query_sample
  FROM (SELECT date_trunc(''minute'', a.sample_time) AS minute_ts, count(DISTINCT a.sampleid) AS points
          FROM gs_asp a
         WHERE a.sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
           AND a.sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
         GROUP BY date_trunc(''minute'', a.sample_time)) m
  LEFT JOIN (SELECT date_trunc(''minute'', a.sample_time) AS minute_ts, a.unique_query_id,
                    count(*) AS cnt, substr(min(CAST(a.unique_query AS text)), 1, 80) AS query_sample
               FROM gs_asp a
               JOIN (SELECT b.unique_query_id
                       FROM gs_asp b
                      WHERE b.sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
                        AND b.sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
                        AND b.client_port IS NOT NULL
                        AND b.unique_query_id <> 0
                      GROUP BY b.unique_query_id
                      ORDER BY count(*) DESC, b.unique_query_id
                      LIMIT {{top}}) t ON t.unique_query_id = a.unique_query_id
              WHERE a.sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
                AND a.sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
                AND a.client_port IS NOT NULL
              GROUP BY date_trunc(''minute'', a.sample_time), a.unique_query_id) g
    ON g.minute_ts = m.minute_ts
 ORDER BY m.minute_ts, COALESCE(g.cnt, 0) DESC, COALESCE(g.unique_query_id, 0)
 LIMIT {{limit}};
', '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"top","value":"","type":"INTEGER","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [diag.asp_wait_series]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'diag.asp_wait_series', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT to_char(m.minute_ts, ''YYYY-MM-DD HH24:MI:SS'') AS minute_ts,
       COALESCE(g.wait_event, '''') AS wait_event,
       COALESCE(g.cnt, 0) AS sample_rows,
       m.points AS sample_points,
       round(COALESCE(g.cnt, 0) * 1.0 / m.points, 2) AS avg_active
  FROM (SELECT date_trunc(''minute'', a.sample_time) AS minute_ts, count(DISTINCT a.sampleid) AS points
          FROM gs_asp a
         WHERE a.sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
           AND a.sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
         GROUP BY date_trunc(''minute'', a.sample_time)) m
  LEFT JOIN (SELECT date_trunc(''minute'', a.sample_time) AS minute_ts,
                    COALESCE(NULLIF(CAST(a.event AS text), ''''), ''none'') AS wait_event,
                    count(*) AS cnt
               FROM gs_asp a
              WHERE a.sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
                AND a.sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
                AND a.client_port IS NOT NULL
              GROUP BY date_trunc(''minute'', a.sample_time), COALESCE(NULLIF(CAST(a.event AS text), ''''), ''none'')) g
    ON g.minute_ts = m.minute_ts
 ORDER BY m.minute_ts, COALESCE(g.cnt, 0) DESC, COALESCE(g.wait_event, '''')
 LIMIT {{limit}};
', '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [diag.sql_baseline_compare]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'diag.sql_baseline_compare', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH cur AS (
    SELECT w.win, s.snap_unique_sql_id AS sql_id, s.snap_user_name AS user_name,
           s.snap_node_name AS node_name,
           count(CASE WHEN s.snapshot_id = w.b THEN 1 END) = 1 AND
           count(CASE WHEN s.snapshot_id = w.e THEN 1 END) = 1 AS complete,
           max(CASE WHEN s.snapshot_id = w.e THEN s.snap_n_calls END) -
             max(CASE WHEN s.snapshot_id = w.b THEN s.snap_n_calls END) AS calls,
           max(CASE WHEN s.snapshot_id = w.e THEN s.snap_db_time END) -
             max(CASE WHEN s.snapshot_id = w.b THEN s.snap_db_time END) AS db_us,
           max(CASE WHEN s.snapshot_id = w.e THEN s.snap_cpu_time END) -
             max(CASE WHEN s.snapshot_id = w.b THEN s.snap_cpu_time END) AS cpu_us,
           max(CASE WHEN s.snapshot_id = w.e THEN s.snap_data_io_time END) -
             max(CASE WHEN s.snapshot_id = w.b THEN s.snap_data_io_time END) AS io_us,
           substr(max(CASE WHEN s.snapshot_id = w.e THEN s.snap_query END), 1, 120) AS query_sample
      FROM (VALUES (1, {{cur_b}}, {{cur_e}}), (2, {{base_b}}, {{base_e}})) w(win,b,e)
      JOIN snapshot.snap_summary_statement s ON s.snapshot_id IN (w.b,w.e)
     WHERE s.snapshot_id IN ({{cur_b}}, {{cur_e}}, {{base_b}}, {{base_e}})
     GROUP BY w.win, w.b, w.e, s.snap_unique_sql_id, s.snap_user_name, s.snap_node_name
), totals AS (
    SELECT COALESCE(c.sql_id,b.sql_id) AS sql_id, max(c.user_name)::text AS user_name,
           sum(c.calls)::bigint AS cur_calls, sum(c.db_us)::bigint AS cur_us,
           bool_and(c.sql_id IS NULL OR (c.complete AND COALESCE(c.calls >= 0 AND c.db_us >= 0, false))) AS cur_valid,
           bool_and(c.sql_id IS NOT NULL AND b.sql_id IS NOT NULL AND b.complete AND
                    COALESCE(b.calls >= 0 AND b.db_us >= 0 AND (b.calls > 0 OR b.db_us = 0), false)) AS base_valid,
           sum(b.calls)::bigint AS base_calls, sum(b.db_us)::bigint AS base_us,
           CASE WHEN bool_and(c.sql_id IS NULL OR COALESCE(c.cpu_us >= 0, false)) THEN sum(c.cpu_us) END AS cpu_us,
           CASE WHEN bool_and(c.sql_id IS NULL OR COALESCE(c.io_us >= 0, false)) THEN sum(c.io_us) END AS io_us,
           max(c.query_sample) AS query_sample
      FROM (SELECT * FROM cur WHERE win = 1) c
      FULL OUTER JOIN (SELECT * FROM cur WHERE win = 2) b
        ON c.sql_id = b.sql_id AND c.user_name IS NOT DISTINCT FROM b.user_name
       AND c.node_name IS NOT DISTINCT FROM b.node_name
     GROUP BY COALESCE(c.sql_id,b.sql_id)
)
SELECT sql_id, user_name, cur_calls,
       CASE WHEN base_valid THEN base_calls END AS base_calls,
       round(cur_us / 1000.0, 2) AS cur_db_ms,
       CASE WHEN base_valid THEN round(base_us / 1000.0, 2) END AS base_db_ms,
       CASE WHEN base_valid THEN round((cur_us - base_us) / 1000.0, 2) END AS delta_db_ms,
       round(cur_us / 1000.0 / NULLIF(cur_calls,0), 2) AS cur_avg_ms,
       CASE WHEN base_valid THEN round(base_us / 1000.0 / NULLIF(base_calls,0), 2) END AS base_avg_ms,
       round(cpu_us / 1000.0, 2) AS cur_cpu_ms, round(io_us / 1000.0, 2) AS cur_io_ms,
       CASE WHEN base_valid THEN CASE WHEN base_calls = 0 THEN 1 ELSE 0 END END AS is_new_sql,
       query_sample
  FROM totals WHERE cur_valid AND cur_us > 0 AND cur_calls > 0
 ORDER BY delta_db_ms DESC NULLS LAST, cur_db_ms DESC, sql_id
 LIMIT {{limit}};
', '[{"key":"cur_b","value":"","type":"INTEGER","autoAcquire":false},{"key":"cur_e","value":"","type":"INTEGER","autoAcquire":false},{"key":"base_b","value":"","type":"INTEGER","autoAcquire":false},{"key":"base_e","value":"","type":"INTEGER","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [diag.sql_plan_drift]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'diag.sql_plan_drift', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH samples AS (
  SELECT unique_query_id, db_time, cpu_time, lock_wait_time, start_time, query,
         md5(regexp_replace(nullif(trim(query_plan), ''''),
             ''("(?:[^"]|"")*")|''''(?:[^'''']|'''''''')*''''|\((?:cost|actual)[^)]*\)|[-+]?\m[0-9]+(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?\M'',
             ''\1'', ''g'')) AS plan_sig
    FROM dbe_perf.statement_history
   WHERE start_time >= ''{{begin_time}}''::timestamptz
     AND start_time <= ''{{end_time}}''::timestamptz
     AND unique_query_id <> 0
)
SELECT unique_query_id,
       count(*)::bigint AS exec_cnt,
       count(DISTINCT plan_sig)::bigint AS distinct_plans,
       round(min(db_time) / 1000.0, 2) AS min_ms,
       round(avg(db_time) / 1000.0, 2) AS avg_ms,
       round(max(db_time) / 1000.0, 2) AS max_ms,
       round(sum(db_time) / 1000.0, 2) AS total_ms,
       round(sum(cpu_time) / 1000.0, 2) AS cpu_ms,
       round(sum(lock_wait_time) / 1000.0, 2) AS lock_ms,
       to_char(min(start_time), ''YYYY-MM-DD HH24:MI:SS'') AS first_seen,
       to_char(max(start_time), ''YYYY-MM-DD HH24:MI:SS'') AS last_seen,
       substr(min(query), 1, 120) AS query_sample
  FROM samples
 GROUP BY unique_query_id
HAVING count(DISTINCT plan_sig) > 1
    OR (max(db_time) > 500000 AND max(db_time) > GREATEST(min(db_time), 1000) * 5)
 ORDER BY total_ms DESC
 LIMIT {{limit}};
', '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [diag.stmt_hist_series]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'diag.stmt_hist_series', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT to_char(date_trunc(''minute'', h.start_time), ''YYYY-MM-DD HH24:MI:SS'') AS minute_ts,
       count(*)::bigint AS stmt_cnt,
       sum(CASE WHEN h.is_slow_sql THEN 1 ELSE 0 END)::bigint AS slow_cnt,
       round(avg(h.db_time) / 1000.0, 2) AS avg_ms,
       round(sum(h.db_time) / 1000.0, 2) AS total_ms,
       round(sum(h.cpu_time) / 1000.0, 2) AS cpu_ms,
       round(sum(h.data_io_time) / 1000.0, 2) AS io_ms,
       round(sum(h.lock_wait_time) / 1000.0, 2) AS lock_ms
  FROM dbe_perf.statement_history h
 WHERE h.start_time >= ''{{begin_time}}''::timestamptz
   AND h.start_time <= ''{{end_time}}''::timestamptz
 GROUP BY date_trunc(''minute'', h.start_time)
 ORDER BY date_trunc(''minute'', h.start_time)
 LIMIT {{limit}};
', '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [diag.table_impact]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'diag.table_impact', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT n.nspname::text AS schema_name,
       c.relname::text AS table_name,
       pg_total_relation_size(c.oid)::bigint AS total_bytes,
       pg_relation_size(c.oid)::bigint AS heap_bytes,
       pg_indexes_size(c.oid)::bigint AS idx_bytes,
       c.reltuples::bigint AS est_rows,
       COALESCE(s.n_live_tup, 0)::bigint AS n_live_tup,
       COALESCE(s.n_dead_tup, 0)::bigint AS n_dead_tup,
       COALESCE(s.seq_scan, 0)::bigint AS seq_scan,
       COALESCE(s.seq_tup_read, 0)::bigint AS seq_tup_read,
       COALESCE(s.idx_scan, 0)::bigint AS idx_scan,
       COALESCE(s.n_tup_ins, 0)::bigint AS n_tup_ins,
       COALESCE(s.n_tup_upd, 0)::bigint AS n_tup_upd,
       COALESCE(s.n_tup_del, 0)::bigint AS n_tup_del,
       COALESCE(s.n_tup_hot_upd, 0)::bigint AS n_tup_hot_upd,
       COALESCE(s.autovacuum_count, 0)::bigint AS autovac_cnt,
       COALESCE(array_to_string(c.reloptions, '',''), '''') AS reloptions,
       (SELECT count(*) FROM pg_index i WHERE i.indrelid = c.oid)::bigint AS index_cnt,
       (SELECT count(*) FROM pg_constraint k WHERE k.conrelid = c.oid AND k.contype = ''f'')::bigint AS fk_out_cnt,
       (SELECT count(*) FROM pg_constraint k WHERE k.confrelid = c.oid AND k.contype = ''f'')::bigint AS fk_in_cnt
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
 WHERE c.relname = ANY(string_to_array(''{{names}}'', '',''))
   AND c.relkind IN (''r'', ''p'')
   AND n.nspname NOT IN (''pg_catalog'',''information_schema'',''dbe_perf'',''snapshot'')
 LIMIT 100;
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"names","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [diag.wdr_wait_series]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'diag.wdr_wait_series', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT s.snapshot_id,
       to_char(s.start_ts, ''YYYY-MM-DD HH24:MI:SS'') AS start_ts,
       w.snap_type::text AS wait_type,
       sum(w.snap_total_wait_time)::bigint AS total_wait_us,
       sum(w.snap_wait)::bigint AS wait_cnt
  FROM snapshot.snapshot s
  JOIN snapshot.snap_global_wait_events w ON w.snapshot_id = s.snapshot_id
 WHERE s.snapshot_id BETWEEN {{begin_snap}} AND {{end_snap}}
   AND w.snap_type IN (''LOCK_EVENT'', ''LWLOCK_EVENT'', ''IO_EVENT'', ''STATUS'')
 GROUP BY s.snapshot_id, s.start_ts, w.snap_type
 ORDER BY s.snapshot_id, total_wait_us DESC
 LIMIT 1000;
', '[{"key":"begin_snap","value":"","type":"INTEGER","autoAcquire":false},{"key":"end_snap","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [diag.xact_rollback_risk]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'diag.xact_rollback_risk', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT a.pid,
       a.sessionid,
       COALESCE(a.datname::text, '''') AS datname,
       COALESCE(a.usename::text, '''') AS usename,
       COALESCE(a.application_name::text, '''') AS app_name,
       COALESCE(a.state::text, '''') AS state,
       COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - a.xact_start))::bigint, 0) AS xact_sec,
       COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - a.state_change))::bigint, 0) AS state_sec,
       (SELECT count(*) FROM pg_locks l WHERE l.pid = a.pid AND l.granted)::bigint AS held_locks,
       (SELECT count(*) FROM pg_locks l WHERE l.pid = a.pid AND l.granted AND l.mode NOT IN (''AccessShareLock'',''RowShareLock''))::bigint AS write_locks,
       (SELECT count(*) FROM pg_thread_wait_status w WHERE w.block_sessionid = a.sessionid)::bigint AS direct_waiters,
       (SELECT max(m.used_mem) FROM dbe_perf.session_memory m WHERE m.sessid = a.sessionid::text OR m.sessid LIKE concat(''%.'', a.sessionid::text))::bigint AS used_mem_mb,
       substr(COALESCE(a.query, ''''), 1, 160) AS query_sample
  FROM pg_stat_activity a
 WHERE a.pid = {{pid}} OR a.sessionid = {{pid}}
 LIMIT 5;
', '[{"key":"pid","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [emergency.snapshot_capture]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'emergency.snapshot_capture', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT a.pid,
       a.sessionid,
       CASE WHEN a.client_port IS NULL THEN 0 ELSE 1 END AS client_connection,
       COALESCE(a.datname::text, '''') AS datname,
       COALESCE(a.usename::text, '''') AS usename,
       COALESCE(a.application_name::text, '''') AS app_name,
       COALESCE(host(a.client_addr), ''local'') AS client_ip,
       COALESCE(a.state::text, '''') AS state,
       COALESCE(w.wait_status::text, '''') AS wait_status,
       COALESCE(w.wait_event::text, '''') AS wait_event,
       COALESCE(w.lockmode::text, '''') AS lockmode,
       COALESCE(w.block_sessionid, 0)::bigint AS block_sessionid,
       COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - a.xact_start))::bigint, 0) AS xact_sec,
       COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - a.query_start))::bigint, 0) AS query_sec,
       COALESCE(a.unique_sql_id, 0)::bigint AS unique_sql_id,
       substr(COALESCE(a.query, ''''), 1, 160) AS query_sample
  FROM pg_stat_activity a
  LEFT JOIN (
       SELECT DISTINCT ON (sessionid)
              sessionid, wait_status, wait_event, lockmode, block_sessionid
         FROM pg_thread_wait_status
        ORDER BY sessionid, CASE WHEN block_sessionid IS NOT NULL THEN 0 ELSE 1 END, wait_status
  ) w ON w.sessionid = a.sessionid
 WHERE a.pid <> pg_backend_pid()
   AND (a.state <> ''idle'' OR w.block_sessionid IS NOT NULL)
 ORDER BY CASE WHEN w.block_sessionid IS NOT NULL THEN 0 ELSE 1 END, xact_sec DESC, query_sec DESC
 LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [env.app_connections]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'env.app_connections', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT COALESCE(datname::text, '''') AS datname,
       COALESCE(usename::text, '''') AS usename,
       COALESCE(application_name::text, '''') AS app_name,
       COALESCE(host(client_addr), ''local'') AS client_ip,
       COALESCE(state::text, ''unknown'') AS state,
       count(*)::bigint AS conn_cnt,
       COALESCE(max(EXTRACT(EPOCH FROM (clock_timestamp() - xact_start)))::bigint, 0) AS max_xact_sec,
       COALESCE(max(EXTRACT(EPOCH FROM (clock_timestamp() - backend_start)))::bigint, 0) AS oldest_conn_sec,
       COALESCE(min(EXTRACT(EPOCH FROM (clock_timestamp() - backend_start)))::bigint, 0) AS newest_conn_sec,
       COALESCE(max(CASE WHEN state = ''idle''
                         THEN EXTRACT(EPOCH FROM (clock_timestamp() - state_change)) END)::bigint, 0) AS max_idle_sec
  FROM pg_stat_activity
 WHERE pid <> pg_backend_pid()
 GROUP BY 1, 2, 3, 4, 5
 ORDER BY conn_cnt DESC
 LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [env.fingerprint]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'env.fingerprint', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH guc_part AS (
    SELECT string_agg(concat(name::text, ''='', COALESCE(reset_val, '''')), ''|'' ORDER BY name::text) AS val
      FROM pg_settings
     WHERE reset_val IS DISTINCT FROM boot_val
       AND source NOT IN (''client'', ''override'')
       AND name::text NOT IN (''application_name'', ''client_encoding'', ''DateStyle'', ''TimeZone'',
                              ''lc_messages'', ''lc_monetary'', ''lc_numeric'', ''lc_time'')
),
role_part AS (
    SELECT string_agg(concat(setdatabase::text, '':'', setrole::text, ''='', COALESCE(array_to_string(setconfig, '',''), '''')), ''|'' ORDER BY setdatabase, setrole) AS val
      FROM pg_db_role_setting
),
rel_part AS (
    SELECT string_agg(concat(n.nspname::text, ''.'', c.relname::text, ''='', array_to_string(c.reloptions, '','')), ''|'' ORDER BY n.nspname::text, c.relname::text) AS val
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE c.reloptions IS NOT NULL
       AND n.nspname::text NOT IN (''pg_catalog'', ''information_schema'', ''dbe_perf'', ''snapshot'')
       AND n.nspname::text NOT LIKE ''pg_toast%''
),
stat_part AS (
    SELECT to_char(max(stats_reset), ''YYYY-MM-DD HH24:MI:SS'') AS val
      FROM pg_stat_database
     WHERE datname::text NOT IN (''template0'', ''template1'')
)
SELECT version()::text AS version,
       to_char(pg_postmaster_start_time(), ''YYYY-MM-DD HH24:MI:SS'') AS start_time,
       CASE WHEN pg_is_in_recovery() THEN 1 ELSE 0 END AS in_recovery,
       (SELECT count(*) FROM pg_settings
         WHERE reset_val IS DISTINCT FROM boot_val
           AND source NOT IN (''client'', ''override'')
           AND name::text NOT IN (''application_name'', ''client_encoding'', ''DateStyle'', ''TimeZone'',
                                  ''lc_messages'', ''lc_monetary'', ''lc_numeric'', ''lc_time''))::bigint AS nondefault_guc_cnt,
       md5(concat(
           COALESCE((SELECT val FROM guc_part), ''EMPTY''), ''#'',
           COALESCE((SELECT val FROM role_part), ''EMPTY''), ''#'',
           COALESCE((SELECT val FROM rel_part), ''EMPTY'')
       ))::text AS guc_md5,
       COALESCE((SELECT val FROM stat_part), '''')::text AS stats_reset;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [env.obs_coverage]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'env.obs_coverage', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT ''statement_history'' AS src,
       GREATEST(
           COALESCE((SELECT reltuples::bigint FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = ''pg_catalog'' AND c.relname = ''statement_history''), 0),
           CASE WHEN EXISTS (SELECT 1 FROM dbe_perf.statement_history LIMIT 1) THEN 1 ELSE 0 END
       )::bigint AS row_cnt,
       COALESCE((SELECT to_char(start_time, ''YYYY-MM-DD HH24:MI:SS'') FROM dbe_perf.statement_history ORDER BY start_time ASC LIMIT 1), '''') AS earliest,
       COALESCE((SELECT to_char(start_time, ''YYYY-MM-DD HH24:MI:SS'') FROM dbe_perf.statement_history ORDER BY start_time DESC LIMIT 1), '''') AS latest
UNION ALL
SELECT ''gs_asp'',
       GREATEST(
           COALESCE((SELECT reltuples::bigint FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = ''pg_catalog'' AND c.relname = ''gs_asp''), 0),
           CASE WHEN EXISTS (SELECT 1 FROM pg_catalog.gs_asp LIMIT 1) THEN 1 ELSE 0 END
       )::bigint,
       COALESCE((SELECT to_char(sample_time, ''YYYY-MM-DD HH24:MI:SS'') FROM pg_catalog.gs_asp ORDER BY sample_time ASC LIMIT 1), ''''),
       COALESCE((SELECT to_char(sample_time, ''YYYY-MM-DD HH24:MI:SS'') FROM pg_catalog.gs_asp ORDER BY sample_time DESC LIMIT 1), '''')
UNION ALL
SELECT concat(''stats_reset:'', datname::text),
       numbackends::bigint,
       COALESCE(to_char(stats_reset, ''YYYY-MM-DD HH24:MI:SS''), ''''),
       to_char(pg_postmaster_start_time(), ''YYYY-MM-DD HH24:MI:SS'')
  FROM pg_stat_database
 WHERE datname NOT IN (''template0'', ''template1'')
 ORDER BY 1;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [env.os_runtime]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'env.os_runtime', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT name::text AS name, value
  FROM dbe_perf.os_runtime
 ORDER BY name;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [env.scheduled_jobs]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'env.scheduled_jobs', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT j.job_id,
       COALESCE(row_to_json(j)->>''job_name'', '''') AS job_name,
       COALESCE(j.dbname::text, '''') AS dbname,
       COALESCE(j.log_user::text, '''') AS log_user,
       COALESCE(j.job_status::text, '''') AS job_status,
       CASE WHEN (row_to_json(j)->>''enable'') IN (''true'', ''t'')
              OR ((row_to_json(j)->>''enable'') IS NULL AND COALESCE(j.job_status::text, '''') <> ''d'')
            THEN 1 ELSE 0 END AS is_enabled,
       COALESCE(j.interval::text, '''') AS interval_expr,
       COALESCE(to_char(j.last_start_date, ''YYYY-MM-DD HH24:MI:SS''), '''') AS last_start,
       COALESCE(to_char(j.last_end_date, ''YYYY-MM-DD HH24:MI:SS''), '''') AS last_end,
       COALESCE(to_char(j.next_run_date, ''YYYY-MM-DD HH24:MI:SS''), '''') AS next_run,
       COALESCE(j.failure_count, 0)::bigint AS failure_count
  FROM pg_catalog.pg_job j
 ORDER BY j.job_id
 LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [env.top_tables]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'env.top_tables', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH base AS (
    SELECT c.oid, c.parttype,
           n.nspname::text AS schema_name,
           c.relname::text AS table_name,
           c.reltuples::bigint AS est_rows,
           CASE WHEN c.parttype IN (''p'', ''s'')
                THEN GREATEST(c.relpages, COALESCE((
                  SELECT sum(p.relpages) FROM pg_partition p
                   WHERE p.parentid = c.oid
                      OR p.parentid IN (SELECT p1.oid FROM pg_partition p1 WHERE p1.parentid = c.oid)
                ), 0))::bigint
                ELSE c.relpages::bigint END AS relpages,
           (COALESCE(st.n_live_tup, 0) + COALESCE(st.n_dead_tup, 0) + COALESCE(st.n_tup_ins, 0))::bigint AS stat_tups,
           COALESCE(array_to_string(c.reloptions, '',''), '''') AS reloptions
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
      LEFT JOIN pg_stat_user_tables st ON st.relid = c.oid
     WHERE c.relkind IN (''r'', ''p'')
       AND n.nspname NOT IN (''pg_catalog'',''information_schema'',''dbe_perf'',''snapshot'',''sys'',''pkg_service'',''cstore'',''db4ai'',''dbe_pldebugger'',''dbe_pldeveloper'',''pkg_util'',''blockchain'',''sqladvisor'',''dbe_sql_util'',''dolphin_catalog'',''performance_schema'')
       AND n.nspname NOT LIKE ''pg_toast%''
       AND NOT EXISTS (
           SELECT 1 FROM pg_depend dep WHERE dep.classid = ''pg_catalog.pg_class''::regclass
             AND dep.objid = c.oid AND dep.deptype = ''e'' AND dep.refclassid = ''pg_catalog.pg_extension''::regclass)
),
candidates AS (
    (SELECT oid FROM base
      ORDER BY GREATEST(relpages * 8192, COALESCE(est_rows, 0) * 128, stat_tups * 128) DESC, oid DESC
      LIMIT GREATEST({{limit}} * 3, 50))
    UNION
    (SELECT oid FROM base WHERE parttype IN (''p'', ''s'') AND relpages = 0
      ORDER BY GREATEST(COALESCE(est_rows, 0), stat_tups) DESC, oid DESC
      LIMIT GREATEST({{limit}} * 3, 50))
    UNION
    (SELECT oid FROM base
      ORDER BY COALESCE(pg_total_relation_size(oid), 0) DESC, oid DESC
      LIMIT GREATEST({{limit}} * 3, 50))
),
cand AS (
    SELECT base.* FROM candidates JOIN base ON base.oid = candidates.oid
)
SELECT cand.schema_name,
       cand.table_name,
       pg_total_relation_size(cand.oid)::bigint AS total_bytes,
       pg_relation_size(cand.oid)::bigint AS table_bytes,
       cand.est_rows,
       cand.relpages,
       COALESCE(s.n_live_tup, 0)::bigint AS n_live_tup,
       COALESCE(s.n_dead_tup, 0)::bigint AS n_dead_tup,
       COALESCE(s.seq_scan, 0)::bigint AS seq_scan,
       COALESCE(s.idx_scan, 0)::bigint AS idx_scan,
       (SELECT count(*) FROM pg_index i WHERE i.indrelid = cand.oid)::bigint AS index_cnt,
       cand.reloptions,
       COALESCE(to_char(GREATEST(s.last_vacuum, s.last_autovacuum), ''YYYY-MM-DD HH24:MI:SS''), '''') AS last_vac,
       COALESCE(to_char(GREATEST(s.last_analyze, s.last_autoanalyze), ''YYYY-MM-DD HH24:MI:SS''), '''') AS last_ana
  FROM cand
  LEFT JOIN pg_stat_user_tables s ON s.relid = cand.oid
 ORDER BY total_bytes DESC
 LIMIT {{limit}};
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [env.version_probe]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'env.version_probe', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT ''version'' AS item, version() AS val
UNION ALL
SELECT ''start_time'', to_char(pg_postmaster_start_time(), ''YYYY-MM-DD HH24:MI:SS'')
UNION ALL
SELECT ''db_now'', to_char(clock_timestamp(), ''YYYY-MM-DD HH24:MI:SS'')
UNION ALL
SELECT ''timezone'', current_setting(''TimeZone'')
UNION ALL
SELECT ''in_recovery'', CASE WHEN pg_is_in_recovery() THEN ''1'' ELSE ''0'' END
UNION ALL
SELECT concat(''db_collate:'', d.datname::text), COALESCE(d.datcollate::text, '''')
  FROM pg_database d
 WHERE NOT d.datistemplate
UNION ALL
SELECT concat(''db_compat:'', d.datname::text), COALESCE(d.datcompatibility::text, '''')
  FROM pg_database d
 WHERE NOT d.datistemplate
UNION ALL
SELECT concat(''rel:'', n.nspname::text, ''.'', c.relname::text), c.relkind::text
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE (n.nspname = ''pg_catalog'' AND c.relname IN (''pg_object'',''pg_job'',''pg_statistic_history'',''pg_statistic_lock'',''gs_sql_limit'',''gs_asp''))
    OR (n.nspname = ''dbe_perf'' AND c.relname IN (''os_runtime'',''instance_time'',''statement'',''statement_history'',''memory_node_detail'',''pg_indexes_verbose''))
    OR (n.nspname = ''snapshot'' AND c.relname IN (''snapshot'',''snap_global_config_settings'',''snap_summary_statement''))
UNION ALL
SELECT concat(''col:'', n.nspname::text, ''.'', c.relname::text, ''.'', a.attname::text), ''1''
  FROM pg_attribute a
  JOIN pg_class c ON c.oid = a.attrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE a.attnum > 0 AND NOT a.attisdropped
   AND (
     (n.nspname = ''pg_catalog'' AND c.relname = ''pg_stat_user_tables'' AND a.attname IN (''last_seq_scan'',''last_idx_scan''))
     OR (n.nspname = ''pg_catalog'' AND c.relname = ''pg_stat_user_indexes'' AND a.attname = ''last_idx_scan'')
     OR (n.nspname = ''pg_catalog'' AND c.relname = ''pg_stat_activity'' AND a.attname = ''xlog_quantity'')
     OR (n.nspname = ''dbe_perf'' AND c.relname = ''statement'' AND a.attname IN (''net_trans_time'',''srt1_q''))
     OR (n.nspname = ''dbe_perf'' AND c.relname = ''statement_history'' AND a.attname IN (''used_memory'',''parent_query_id'',''parent_unique_sql_id'',''net_trans_time''))
     OR (n.nspname = ''pg_catalog'' AND c.relname = ''pg_object'' AND a.attname = ''valid'')
   )
UNION ALL
SELECT concat(''func:'', p.proname::text), ''1''
  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE n.nspname IN (''pg_catalog'',''dbe_perf'')
   AND p.proname IN (''gs_get_explain'',''gs_get_kernel_info'',''gs_lwlock_status'',''create_wdr_snapshot'')
GROUP BY 1, 2
ORDER BY 1;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [env.wdr_coverage]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'env.wdr_coverage', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT count(*)::bigint AS total_snaps,
       COALESCE(min(snapshot_id), 0)::bigint AS min_snap_id,
       COALESCE(max(snapshot_id), 0)::bigint AS max_snap_id,
       COALESCE(to_char(min(start_ts), ''YYYY-MM-DD HH24:MI:SS''), '''') AS earliest_ts,
       COALESCE(to_char(max(end_ts), ''YYYY-MM-DD HH24:MI:SS''), '''') AS latest_ts,
       COALESCE(sum(CASE WHEN start_ts >= clock_timestamp() - interval ''24 hours'' THEN 1 ELSE 0 END), 0)::bigint AS snaps_24h,
       COALESCE(sum(CASE WHEN start_ts >= clock_timestamp() - interval ''7 days'' THEN 1 ELSE 0 END), 0)::bigint AS snaps_7d
  FROM snapshot.snapshot;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [env.wdr_load_series]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'env.wdr_load_series', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT s.snapshot_id,
       to_char(s.start_ts, ''YYYY-MM-DD HH24:MI:SS'') AS start_ts,
       to_char(s.end_ts, ''YYYY-MM-DD HH24:MI:SS'') AS end_ts,
       max(CASE WHEN t.snap_stat_name = ''DB_TIME'' THEN t.snap_value END)::bigint AS db_time,
       max(CASE WHEN t.snap_stat_name = ''CPU_TIME'' THEN t.snap_value END)::bigint AS cpu_time,
       max(CASE WHEN t.snap_stat_name = ''DATA_IO_TIME'' THEN t.snap_value END)::bigint AS data_io_time,
       max(CASE WHEN t.snap_stat_name = ''NET_SEND_TIME'' THEN t.snap_value END)::bigint AS net_send_time,
       d.xact_commit::bigint AS xact_commit,
       d.xact_rollback::bigint AS xact_rollback,
       d.blks_read::bigint AS blks_read,
       d.blks_hit::bigint AS blks_hit,
       d.temp_bytes::bigint AS temp_bytes,
       d.deadlocks::bigint AS deadlocks
  FROM snapshot.snapshot s
  LEFT JOIN snapshot.snap_global_instance_time t
    ON t.snapshot_id = s.snapshot_id AND t.snapshot_id BETWEEN {{begin_snap}} AND {{end_snap}}
  LEFT JOIN (
       SELECT snapshot_id,
              sum(snap_xact_commit) AS xact_commit,
              sum(snap_xact_rollback) AS xact_rollback,
              sum(snap_blks_read) AS blks_read,
              sum(snap_blks_hit) AS blks_hit,
              sum(snap_temp_bytes) AS temp_bytes,
              sum(snap_deadlocks) AS deadlocks
         FROM snapshot.snap_summary_stat_database
        WHERE snapshot_id BETWEEN {{begin_snap}} AND {{end_snap}}
        GROUP BY snapshot_id
  ) d ON d.snapshot_id = s.snapshot_id
 WHERE s.snapshot_id BETWEEN {{begin_snap}} AND {{end_snap}}
 GROUP BY s.snapshot_id, s.start_ts, s.end_ts, d.xact_commit, d.xact_rollback, d.blks_read, d.blks_hit, d.temp_bytes, d.deadlocks
 ORDER BY s.snapshot_id
 LIMIT 500;
', '[{"key":"begin_snap","value":"","type":"INTEGER","autoAcquire":false},{"key":"end_snap","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [explain.active_pid]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'explain.active_pid', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT pid, unique_sql_id, query, query_start
  FROM pg_stat_activity
 WHERE unique_sql_id = {{sql_id}}
   AND state = ''active''
   AND pid <> pg_backend_pid()
 ORDER BY query_start
 LIMIT 1;
', '[{"key":"sql_id","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [explain.from_history]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'explain.from_history', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT schema_name, query
FROM dbe_perf.statement_history
WHERE unique_query_id = {{sid}}
  AND query NOT LIKE ''/* missing SQL statement%''
ORDER BY start_time DESC
LIMIT 1;
', '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [explain.from_statement]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'explain.from_statement', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT query, user_name FROM dbe_perf.statement
WHERE unique_sql_id = {{sid}}
  AND query IS NOT NULL
  AND LENGTH(TRIM(query)) > 0
LIMIT 1;
', '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [explain.kernel_funcs]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'explain.kernel_funcs', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT ''version'' AS item, version() AS detail
UNION ALL
SELECT concat(''func:'', p.proname::text) AS item, pg_get_function_arguments(p.oid) AS detail
  FROM pg_proc p
 WHERE p.proname IN (''gs_get_explain'', ''gs_get_kernel_info'');
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [explain.plan_from_history]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'explain.plan_from_history', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT db_name::text, schema_name, query,
       to_char(start_time, ''YYYY-MM-DD HH24:MI:SS.US'') AS start_time,
       round(db_time / 1000.0, 1) AS db_time_ms,
       round(extract(epoch FROM (finish_time - start_time))::numeric * 1000, 3) AS elapsed_ms,
       n_returned_rows, n_tuples_returned, n_tuples_fetched,
       query_plan
  FROM dbe_perf.statement_history
 WHERE unique_query_id = {{sid}}
   AND length(query_plan) > 0
 ORDER BY start_time DESC
 LIMIT 8;
', '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [explain.plan_text]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'explain.plan_text', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'EXPLAIN (ANALYZE false, BUFFERS false, FORMAT TEXT) {{sql}}
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"sql","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [explain.plan_text_analyze]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'explain.plan_text_analyze', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'EXPLAIN (ANALYZE false, BUFFERS false, FORMAT TEXT) {{sql}}
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"sql","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [explain.relation_schemas]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'explain.relation_schemas', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT n.nspname::text AS nspname, c.relname::text AS relname
FROM pg_class c
LEFT JOIN pg_namespace n ON c.relnamespace = n.oid
WHERE c.relname IN ({{names}}) AND c.relkind IN (''r'',''v'',''p'',''m'',''f'');
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"names","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [explain.runtime_plan]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'explain.runtime_plan', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT gs_get_explain({{pid}}::bigint) AS plan;
', '[{"key":"pid","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [explain.runtime_plan_int4]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'explain.runtime_plan_int4', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT gs_get_explain({{pid}}::integer) AS plan;
', '[{"key":"pid","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [explain.session_by_pid]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'explain.session_by_pid', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT pid, unique_sql_id, query, query_start, state
  FROM pg_stat_activity
 WHERE pid = {{pid}}
 LIMIT 1;
', '[{"key":"pid","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.archive_mode]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.archive_mode', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT setting FROM pg_settings WHERE name=''archive_mode'';
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.archive_status]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.archive_status', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT s.node_name AS node_name,
       s.archive_node AS archive_node,
       s.restart_lsn AS archive_lsn,
       s.current_xlog_location AS current_lsn,
       CASE WHEN COALESCE(s.restart_lsn, '''') = '''' OR COALESCE(s.current_xlog_location, '''') = '''' THEN NULL
            ELSE pg_xlog_location_diff(s.current_xlog_location, s.restart_lsn)::bigint END AS lag_bytes,
       CASE WHEN gs_pitr_get_warning_for_xlog_force_recycle() THEN 1 ELSE 0 END AS force_recycle_warn,
       to_char(now(), ''YYYY-MM-DD HH24:MI:SS'') AS now
  FROM gs_global_archive_status s
 ORDER BY s.node_name;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.bgwriter]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.bgwriter', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT checkpoints_timed, checkpoints_req FROM pg_stat_bgwriter;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.conn_concentration]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.conn_concentration', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT COALESCE(query,'''') q, count(*) c, sum(count(*)) OVER () AS total
FROM pg_stat_activity
WHERE state=''active'' AND COALESCE(query,'''')<>'''' AND client_port IS NOT NULL
GROUP BY query ORDER BY c DESC LIMIT 1;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.conn_states]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.conn_states', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT COALESCE(state,''<null>'') AS state, count(*) AS cnt
FROM pg_stat_activity
WHERE sessionid <> 0
GROUP BY state
ORDER BY cnt DESC;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.db_concurrency]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.db_concurrency', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT deadlocks, xact_commit, xact_rollback
FROM pg_stat_database WHERE datname=current_database();
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.hist_long_xact]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.hist_long_xact', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH samples AS (
  SELECT a.sampleid, a.sample_time, a.databaseid, a.cn_id, a.sessionid,
         a.start_time, a.xact_start_time, a.client_port
    FROM gs_asp a
   WHERE a.sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
     AND a.sample_time < CAST(''{{end_time}}'' AS TIMESTAMP)
), target AS (
  SELECT oid FROM pg_database
   WHERE ''{{datname}}'' IS NULL OR ''{{datname}}'' = '''' OR datname = ''{{datname}}''
), coverage AS (
  SELECT count(DISTINCT sampleid) AS points,
         count(DISTINCT date_trunc(''minute'', sample_time)) AS minutes_seen,
         min(sample_time) AS first_sample, max(sample_time) AS last_sample
    FROM samples
), transactions AS (
  SELECT s.databaseid, s.cn_id, s.sessionid, s.start_time, s.xact_start_time,
         max(s.sample_time) AS last_seen,
         floor(extract(epoch FROM (max(s.sample_time) - s.xact_start_time)))::bigint AS age_seconds
    FROM samples s JOIN target d ON d.oid = s.databaseid
   WHERE s.client_port IS NOT NULL AND s.xact_start_time IS NOT NULL
     AND s.sessionid IS NOT NULL AND s.sample_time >= s.xact_start_time
   GROUP BY s.databaseid, s.cn_id, s.sessionid, s.start_time, s.xact_start_time
  HAVING extract(epoch FROM (max(s.sample_time) - s.xact_start_time)) >= {{threshold_s}}
)
SELECT c.points AS sample_points, c.minutes_seen AS covered_minutes,
       to_char(c.first_sample, ''YYYY-MM-DD HH24:MI:SS'') AS first_sample,
       to_char(c.last_sample, ''YYYY-MM-DD HH24:MI:SS'') AS last_sample,
       (SELECT count(*) FROM target) AS database_found,
       (SELECT count(*) FROM transactions) AS matched,
       t.cn_id AS node_id, t.sessionid::text AS session_id,
       to_char(t.xact_start_time, ''YYYY-MM-DD HH24:MI:SS'') AS started,
       to_char(t.last_seen, ''YYYY-MM-DD HH24:MI:SS'') AS last_seen, t.age_seconds AS age_seconds
  FROM coverage c LEFT JOIN transactions t ON 1 = 1
 ORDER BY t.age_seconds DESC NULLS LAST, t.cn_id, t.sessionid, t.xact_start_time
 LIMIT {{limit}};
', '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"datname","value":"","type":"STRING","autoAcquire":false},{"key":"threshold_s","value":"","type":"INTEGER","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.invalid_index]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.invalid_index', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT count(*) AS cnt FROM pg_index WHERE NOT indisvalid;
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.live_counters]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.live_counters', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT ''now'' AS item, to_char(now(), ''YYYY-MM-DD HH24:MI:SS'') AS value
UNION ALL
SELECT ''postmaster_start'', to_char(pg_postmaster_start_time(), ''YYYY-MM-DD HH24:MI:SS'')
UNION ALL
SELECT ''stats_reset'', COALESCE(to_char(max(stats_reset), ''YYYY-MM-DD HH24:MI:SS''), '''')
  FROM pg_stat_database
UNION ALL
SELECT ''db_time_us'', COALESCE(sum(value), 0)::text
  FROM dbe_perf.global_instance_time WHERE stat_name = ''DB_TIME''
UNION ALL
SELECT ''cpu_time_us'', COALESCE(sum(value), 0)::text
  FROM dbe_perf.global_instance_time WHERE stat_name = ''CPU_TIME''
UNION ALL
SELECT ''xact_commit'', COALESCE(sum(xact_commit), 0)::text FROM pg_stat_database
UNION ALL
SELECT ''xact_rollback'', COALESCE(sum(xact_rollback), 0)::text FROM pg_stat_database
UNION ALL
SELECT ''deadlocks'', COALESCE(sum(deadlocks), 0)::text FROM pg_stat_database
UNION ALL
SELECT ''temp_bytes'', COALESCE(sum(temp_bytes), 0)::text FROM pg_stat_database
UNION ALL
SELECT ''blks_read'', COALESCE(sum(blks_read), 0)::text FROM pg_stat_database
UNION ALL
SELECT ''blks_hit'', COALESCE(sum(blks_hit), 0)::text FROM pg_stat_database
UNION ALL
SELECT ''ckpt_timed'', COALESCE(sum(checkpoints_timed), 0)::text FROM pg_stat_bgwriter
UNION ALL
SELECT ''ckpt_req'', COALESCE(sum(checkpoints_req), 0)::text FROM pg_stat_bgwriter;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.live_waits]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.live_waits', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT type  AS wait_class,
       event AS event,
       sum(wait)            AS waits,
       sum(total_wait_time) AS wait_us
  FROM dbe_perf.global_wait_events
 WHERE upper(type) NOT IN (''STATUS'',''NONE'')
 GROUP BY type, event
HAVING sum(wait) > 0;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.long_xact]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.long_xact', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT pid,
       COALESCE(usename,'''') AS usename,
       state,
       waiting,
       EXTRACT(EPOCH FROM (now()-xact_start))   AS xact_age_s,
       EXTRACT(EPOCH FROM (now()-state_change)) AS state_age_s,
       COALESCE(query,'''') AS query
FROM pg_stat_activity
WHERE state IN (''active'',''idle in transaction'') AND xact_start IS NOT NULL
  AND client_port IS NOT NULL
  AND pid <> pg_backend_pid()
ORDER BY xact_start
LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.overview]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.overview', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT
  CASE WHEN sum(blks_hit)+sum(blks_read)=0 THEN 100
       ELSE round(100.0*sum(blks_hit)/(sum(blks_hit)+sum(blks_read)),2) END AS cache_hit_pct,
  (SELECT count(*) FROM pg_stat_activity WHERE sessionid <> 0)::bigint AS numbackends,
  (SELECT setting::bigint FROM pg_settings WHERE name=''max_connections'') AS max_conn,
  pg_is_in_recovery() AS in_recovery,
  (SELECT COALESCE(EXTRACT(EPOCH FROM now()-min(xact_start)),0)::bigint
   FROM pg_stat_activity
   WHERE state IN (''active'',''idle in transaction'') AND xact_start IS NOT NULL
     AND client_port IS NOT NULL) AS oldest_xact_s
FROM pg_stat_database;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.partitions]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.partitions', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT n.nspname::text AS schema,
       c.relname::text AS "table",
       count(*)  AS parts,
       COALESCE(max(CASE p.partstrategy WHEN ''r'' THEN ''r'' WHEN ''i'' THEN ''i'' WHEN ''l'' THEN ''l''
                                        WHEN ''a'' THEN ''a'' WHEN ''h'' THEN ''h'' WHEN ''n'' THEN ''n''
                                        ELSE ''?'' END), '''') AS strategy
  FROM pg_partition p
  JOIN pg_class c     ON c.oid = p.parentid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE p.parttype = ''p''
   AND n.nspname NOT IN (''pg_catalog'',''information_schema'',''snapshot'',''dbe_perf'',
                         ''dbe_pldeveloper'',''cstore'',''pg_toast'')
 GROUP BY n.nspname, c.relname
 ORDER BY parts DESC;
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.prepared_xacts]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.prepared_xacts', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT count(*) AS cnt FROM pg_prepared_xacts;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.replication]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.replication', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT r.application_name,
       COALESCE(r.client_addr::text,'''') AS client_addr,
       r.state, r.sync_state,
       pg_xlog_location_diff(r.sender_sent_location, r.receiver_replay_location)::bigint AS lag_bytes,
       p.primary_lsn,
       r.sender_sent_location     AS sent_lsn,
       r.receiver_write_location  AS write_lsn,
       r.receiver_flush_location  AS flush_lsn,
       r.receiver_replay_location AS replay_lsn,
       pg_xlog_location_diff(p.primary_lsn, r.sender_sent_location)                AS send_lag_bytes,
       pg_xlog_location_diff(r.sender_sent_location, r.receiver_write_location)    AS write_lag_bytes,
       pg_xlog_location_diff(r.receiver_write_location, r.receiver_flush_location) AS flush_lag_bytes,
       pg_xlog_location_diff(r.receiver_flush_location, r.receiver_replay_location) AS replay_lag_bytes,
       w.receiver_received_location AS received_lsn,
       pg_xlog_location_diff(w.sender_sent_location, w.receiver_received_location) AS net_lag_bytes
FROM pg_stat_replication r
     CROSS JOIN (SELECT CASE WHEN pg_is_in_recovery() THEN NULL
                             ELSE pg_current_xlog_location()::text END AS primary_lsn) p
     LEFT JOIN pg_stat_get_wal_senders() w ON w.pid = r.pid;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.slow_sql]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.slow_sql', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT
  unique_sql_id::text,
  LEFT(REGEXP_REPLACE(query, ''\s+'', '' '', ''g''), 180) AS query,
  n_calls AS calls,
  ROUND((total_elapse_time/NULLIF(n_calls,0))/1000::numeric, 2) AS avg_ms,
  ROUND(total_elapse_time/1000000::numeric, 2) AS total_sec,
  ROUND(cpu_time/1000000::numeric, 2) AS cpu_sec,
  n_returned_rows AS rows,
  user_name
FROM dbe_perf.statement
WHERE (total_elapse_time/NULLIF(n_calls,0))/1000 > {{threshold_ms}}
  AND n_calls > 0
ORDER BY total_elapse_time/NULLIF(n_calls,0) DESC
LIMIT {{limit}};
', '[{"key":"threshold_ms","value":"","type":"INTEGER","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.snap_counters]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.snap_counters', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT ''snap_at'' AS item,
       to_char((SELECT start_ts FROM snapshot.snapshot WHERE snapshot_id = {{snap}}),
               ''YYYY-MM-DD HH24:MI:SS'') AS value
UNION ALL
SELECT ''db_time_us'', COALESCE(sum(snap_value), 0)::text
  FROM snapshot.snap_global_instance_time WHERE snapshot_id = {{snap}} AND snap_stat_name = ''DB_TIME''
UNION ALL
SELECT ''cpu_time_us'', COALESCE(sum(snap_value), 0)::text
  FROM snapshot.snap_global_instance_time WHERE snapshot_id = {{snap}} AND snap_stat_name = ''CPU_TIME''
UNION ALL
SELECT ''xact_commit'', COALESCE(sum(snap_xact_commit), 0)::text
  FROM snapshot.snap_summary_stat_database WHERE snapshot_id = {{snap}}
UNION ALL
SELECT ''xact_rollback'', COALESCE(sum(snap_xact_rollback), 0)::text
  FROM snapshot.snap_summary_stat_database WHERE snapshot_id = {{snap}}
UNION ALL
SELECT ''deadlocks'', COALESCE(sum(snap_deadlocks), 0)::text
  FROM snapshot.snap_summary_stat_database WHERE snapshot_id = {{snap}}
UNION ALL
SELECT ''temp_bytes'', COALESCE(sum(snap_temp_bytes), 0)::text
  FROM snapshot.snap_summary_stat_database WHERE snapshot_id = {{snap}}
UNION ALL
SELECT ''blks_read'', COALESCE(sum(snap_blks_read), 0)::text
  FROM snapshot.snap_summary_stat_database WHERE snapshot_id = {{snap}}
UNION ALL
SELECT ''blks_hit'', COALESCE(sum(snap_blks_hit), 0)::text
  FROM snapshot.snap_summary_stat_database WHERE snapshot_id = {{snap}}
UNION ALL
SELECT ''ckpt_timed'', COALESCE(sum(snap_checkpoints_timed), 0)::text
  FROM snapshot.snap_global_bgwriter_stat WHERE snapshot_id = {{snap}}
UNION ALL
SELECT ''ckpt_req'', COALESCE(sum(snap_checkpoints_req), 0)::text
  FROM snapshot.snap_global_bgwriter_stat WHERE snapshot_id = {{snap}};
', '[{"key":"snap","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.snap_waits]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.snap_waits', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT snap_type  AS wait_class,
       snap_event AS event,
       sum(snap_wait)            AS waits,
       sum(snap_total_wait_time) AS wait_us
  FROM snapshot.snap_global_wait_events
 WHERE snapshot_id = {{snap}}
   AND upper(snap_type) NOT IN (''STATUS'',''NONE'')
 GROUP BY snap_type, snap_event
HAVING sum(snap_wait) > 0;
', '[{"key":"snap","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.stale_stats]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.stale_stats', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT tbl_name, frozen_pages, cur_pages, frozen_tuples, live_tuples,
       stat_columns, last_analyze, last_autoanalyze
FROM (
  SELECT concat(n.nspname::text, ''.'', c.relname::text) AS tbl_name,
         c.relpages AS frozen_pages,
         pg_relation_size(c.oid) / current_setting(''block_size'')::bigint AS cur_pages,
         c.reltuples::bigint AS frozen_tuples,
         COALESCE(t.n_live_tup, 0) AS live_tuples,
         (SELECT count(*) FROM pg_stats s
           WHERE s.schemaname = n.nspname AND s.tablename = c.relname) AS stat_columns,
         COALESCE(to_char(t.last_analyze, ''YYYY-MM-DD HH24:MI:SS''), ''never'') AS last_analyze,
         COALESCE(to_char(t.last_autoanalyze, ''YYYY-MM-DD HH24:MI:SS''), ''never'') AS last_autoanalyze
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  LEFT JOIN pg_stat_user_tables t ON t.relid = c.oid
  WHERE c.relkind = ''r'' AND n.nspname NOT IN {{schema_filter}}
    AND (c.reltuples > {{min_rows}}
         OR pg_relation_size(c.oid) / current_setting(''block_size'')::bigint > {{min_pages}})
) x
ORDER BY (stat_columns = 0 OR frozen_pages = 0) DESC,
         CASE WHEN frozen_pages > 0
              THEN abs(cur_pages - frozen_pages) * 1.0 / frozen_pages
              ELSE 0 END DESC,
         cur_pages DESC
LIMIT {{limit}};
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"min_rows","value":"","type":"INTEGER","autoAcquire":false},{"key":"min_pages","value":"","type":"INTEGER","autoAcquire":false},{"key":"schema_filter","value":"","type":"STRING","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.standby_replay]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.standby_replay', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT b.is_standby,
       b.receive_lsn,
       b.replay_lsn,
       CASE WHEN b.replay_lsn <> ''0/0''
            THEN pg_xlog_location_diff(b.receive_lsn, b.replay_lsn) END     AS replay_gap_bytes,
       to_char(b.replay_ts, ''YYYY-MM-DD HH24:MI:SS'')                       AS last_replay_at,
       date_part(''epoch'', clock_timestamp() - b.replay_ts)::bigint         AS replay_delay_s,
       n.receiver_count,
       row_to_json(w)->>''receiver_pid''                                     AS receiver_pid,
       row_to_json(w)->>''state''                                            AS receiver_state,
       row_to_json(w)->>''peer_role''                                        AS peer_role,
       row_to_json(w)->>''peer_state''                                       AS peer_state,
       row_to_json(w)->>''sender_flush_location''                            AS primary_flush_lsn,
       row_to_json(w)->>''receiver_received_location''                       AS received_lsn,
       row_to_json(w)->>''receiver_write_location''                          AS write_lsn,
       row_to_json(w)->>''receiver_flush_location''                          AS flush_lsn,
       row_to_json(w)->>''sync_percent''                                     AS sync_percent,
       row_to_json(w)->>''channel''                                          AS channel,
       COALESCE((SELECT setting FROM pg_settings WHERE name = ''max_standby_streaming_delay''), '''') AS max_standby_streaming_delay,
       COALESCE((SELECT setting FROM pg_settings WHERE name = ''recovery_min_apply_delay''), '''')    AS recovery_min_apply_delay,
       COALESCE((SELECT setting FROM pg_settings WHERE name = ''enable_dcf''), '''')                  AS enable_dcf
  FROM (SELECT CASE WHEN pg_is_in_recovery() THEN 1 ELSE 0 END AS is_standby,
               CASE WHEN pg_is_in_recovery()
                    THEN pg_last_xlog_receive_location()::text END AS receive_lsn,
               CASE WHEN pg_is_in_recovery()
                    THEN substring(pg_last_xlog_replay_location()::text FROM ''[0-9A-Fa-f]+/[0-9A-Fa-f]+'') END AS replay_lsn,
               CASE WHEN pg_is_in_recovery()
                    THEN pg_last_xact_replay_timestamp() END AS replay_ts) b
  CROSS JOIN (SELECT count(*) AS receiver_count FROM pg_stat_get_wal_receiver()) n
  LEFT JOIN pg_stat_get_wal_receiver() w ON 1 = 1;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.stats_window]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.stats_window', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT COALESCE(to_char(stats_reset, ''YYYY-MM-DD HH24:MI:SS''), ''never'') AS stats_reset,
       COALESCE(EXTRACT(EPOCH FROM (now() - stats_reset)), -1) AS window_seconds
FROM pg_stat_database
WHERE datname = current_database();
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.storage]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.storage', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT ''database'' AS kind,
       d.datname  AS name,
       CASE WHEN has_database_privilege(d.oid, ''CONNECT'')
            THEN pg_database_size(d.oid)::bigint END AS bytes
  FROM pg_database d
 WHERE d.datallowconn
UNION ALL
SELECT ''tablespace'' AS kind,
       t.spcname    AS name,
       CASE WHEN has_tablespace_privilege(t.oid, ''CREATE'')
              OR t.oid = (SELECT dattablespace FROM pg_database WHERE datname = current_database())
            THEN pg_tablespace_size(t.oid)::bigint END AS bytes
  FROM pg_tablespace t
 ORDER BY bytes DESC NULLS LAST;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.sync_commit]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.sync_commit', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT ''peers_configured'' AS item,
       (SELECT count(*)::text FROM pg_settings
         WHERE name LIKE ''replconninfo%'' AND COALESCE(setting,'''') <> '''') AS value
UNION ALL
SELECT ''in_recovery'' AS item, pg_is_in_recovery()::text AS value
UNION ALL
SELECT ''sync_commit'' AS item,
       COALESCE((SELECT setting FROM pg_settings WHERE name=''synchronous_commit''),'''') AS value
UNION ALL
SELECT ''standby_names'' AS item,
       COALESCE((SELECT setting FROM pg_settings WHERE name=''synchronous_standby_names''),'''') AS value;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.table_writes]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.table_writes', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT CASE WHEN s.schemaname = ''pg_toast'' THEN pn.nspname::text ELSE s.schemaname::text END AS schema,
       CASE WHEN s.schemaname = ''pg_toast'' THEN pc.relname::text ELSE s.relname::text END AS "table",
       CASE WHEN s.schemaname = ''pg_toast'' THEN 1 ELSE 0 END AS is_toast,
       s.n_tup_ins, s.n_tup_upd, s.n_tup_del,
       CASE WHEN s.schemaname = ''pg_toast'' THEN pg_relation_size(s.relid) END AS toast_bytes
  FROM pg_stat_all_tables s
  LEFT JOIN pg_class pc     ON s.schemaname = ''pg_toast'' AND pc.reltoastrelid = s.relid
  LEFT JOIN pg_namespace pn ON pn.oid = pc.relnamespace
 WHERE s.n_tup_ins + s.n_tup_upd + s.n_tup_del > 0
   AND ((s.schemaname <> ''pg_toast''
         AND s.schemaname NOT IN (''pg_catalog'',''information_schema'',''snapshot'',''dbe_perf'',''dbe_pldeveloper'',''cstore''))
     OR (s.schemaname = ''pg_toast'' AND pn.nspname IS NOT NULL
         AND pn.nspname NOT IN (''pg_catalog'',''information_schema'',''snapshot'',''dbe_perf'',''dbe_pldeveloper'',''cstore'',''pg_toast'')))
 ORDER BY s.last_data_changed DESC NULLS LAST
 LIMIT {{limit}};
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.thread_pool]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.thread_pool', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT ''enable_thread_pool'' AS item,
       COALESCE((SELECT setting FROM pg_settings WHERE name=''enable_thread_pool''),'''') AS value
UNION ALL
SELECT ''thread_pool_attr'' AS item,
       COALESCE((SELECT setting FROM pg_settings WHERE name=''thread_pool_attr''),'''') AS value
UNION ALL
SELECT ''max_connections'' AS item,
       COALESCE((SELECT setting FROM pg_settings WHERE name=''max_connections''),'''') AS value
UNION ALL
SELECT ''real_sessions'' AS item,
       (SELECT count(*)::text FROM pg_stat_activity WHERE sessionid <> 0) AS value;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.unused_index]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.unused_index', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT concat(s.schemaname::text, ''.'', s.indexrelname::text) AS idx_name,
       s.relname::text AS table_name,
       s.idx_scan,
       s.idx_tup_read,
       s.idx_tup_fetch,
       pg_relation_size(s.indexrelid) AS idx_bytes,
       CASE WHEN i.indisprimary THEN 1 ELSE 0 END AS indisprimary,
       CASE WHEN i.indisunique THEN 1 ELSE 0 END AS indisunique,
       COALESCE(ts.seq_scan, 0) AS table_seq_scan,
       COALESCE(ts.idx_scan, 0) AS table_idx_scan
FROM pg_stat_user_indexes s
JOIN pg_index i ON i.indexrelid = s.indexrelid
LEFT JOIN pg_stat_user_tables ts ON ts.relid = s.relid
WHERE pg_relation_size(s.indexrelid) > {{min_bytes}}
  AND s.schemaname NOT IN {{schema_filter}}
ORDER BY s.idx_scan ASC, pg_relation_size(s.indexrelid) DESC
LIMIT {{limit}};
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"min_bytes","value":"","type":"INTEGER","autoAcquire":false},{"key":"schema_filter","value":"","type":"STRING","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.wal_slots]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.wal_slots', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT slot_name,
       COALESCE(slot_type,'''')            AS slot_type,
       COALESCE(database,'''')             AS database,
       active::text                      AS active,
       COALESCE(restart_lsn::text,'''')    AS restart_lsn,
       pg_current_xlog_location()::text  AS current_lsn,
       CASE WHEN restart_lsn::text LIKE ''%/%''
             AND upper(restart_lsn::text) NOT IN (''0/0'', ''FFFFFFFF/FFFFFFFF'')
            THEN pg_xlog_location_diff(pg_current_xlog_location(), restart_lsn)
       END                               AS lag_bytes
  FROM pg_replication_slots
 ORDER BY lag_bytes DESC NULLS LAST, slot_name;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.write_sessions]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.write_sessions', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT sessionid::text AS sessionid,
       pid::text AS pid,
       usename,
       application_name,
       EXTRACT(EPOCH FROM (now() - query_start)) AS query_age_s,
       unique_sql_id::text AS unique_sql_id,
       substr(query, 1, 120) AS query
  FROM pg_stat_activity
 WHERE state = ''active''
   AND pid <> pg_backend_pid()
   AND (lower(ltrim(query)) LIKE ''insert%'' OR lower(ltrim(query)) LIKE ''update%''
        OR lower(ltrim(query)) LIKE ''delete%'' OR lower(ltrim(query)) LIKE ''merge%''
        OR lower(ltrim(query)) LIKE ''copy%'' OR lower(ltrim(query)) LIKE ''call%'')
 ORDER BY query_start
 LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.write_sql]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.write_sql', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT unique_sql_id::text,
       LEFT(REGEXP_REPLACE(COALESCE(NULLIF(REGEXP_REPLACE(query, ''^(\s*(--[^\n]*(\n|$)|/\*([^*]|\*+[^*/])*\*+/))+\s*'', ''''), ''''), query),
                          ''\s+'', '' '', ''g''), 80) AS query,
       n_calls AS calls,
       n_tuples_written AS rows_written,
       ROUND(total_elapse_time/1000000::numeric, 2) AS total_sec
  FROM (SELECT unique_sql_id,
               max(query) AS query,
               sum(n_calls) AS n_calls,
               sum(n_tuples_inserted + n_tuples_updated + n_tuples_deleted) AS n_tuples_written,
               sum(total_elapse_time) AS total_elapse_time
          FROM dbe_perf.statement
         GROUP BY unique_sql_id) s
 WHERE n_tuples_written > 0
 ORDER BY n_tuples_written DESC
 LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.xlog_by_session]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.xlog_by_session', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT sessionid::text AS sessionid,
       pid::text AS pid,
       usename,
       application_name,
       state,
       xlog_quantity,
       unique_sql_id::text AS unique_sql_id,
       substr(query, 1, 120) AS query
  FROM pg_stat_activity
 WHERE xlog_quantity > 0
   AND pid <> pg_backend_pid()
 ORDER BY xlog_quantity DESC
 LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [health.xlog_position]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.xlog_position', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT pg_current_xlog_location()::text AS lsn,
       to_char(clock_timestamp(), ''YYYY-MM-DD HH24:MI:SS.US'') AS at;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [lockwait.chain]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'lockwait.chain', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT w.sessionid       AS sessionid,
       w.block_sessionid AS block_sessionid
  FROM pg_thread_wait_status w
 WHERE w.block_sessionid IS NOT NULL
   AND w.block_sessionid <> 0
   AND w.block_sessionid <> w.sessionid;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [lockwait.hist_pairs]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'lockwait.hist_pairs', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH s AS (
  SELECT a.sessionid, a.block_sessionid, a.event, a.lockmode, a.locktag,
         a.unique_query_id, a.unique_query, a.sample_time
    FROM gs_asp a
   WHERE a.sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
     AND a.sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
     AND a.block_sessionid IS NOT NULL AND a.block_sessionid <> 0
), g AS (
  SELECT sessionid, block_sessionid,
         COALESCE(event, '''') AS event, COALESCE(lockmode, '''') AS lockmode,
         COALESCE(locktag, '''') AS locktag, unique_query_id,
         count(*) AS samples, min(sample_time) AS first_seen, max(sample_time) AS last_seen,
         max(substr(COALESCE(unique_query, ''''), 1, 300)) AS query
    FROM s
   GROUP BY sessionid, block_sessionid, COALESCE(event, ''''), COALESCE(lockmode, ''''),
            COALESCE(locktag, ''''), unique_query_id
), d AS (
  SELECT g.*, CASE WHEN g.locktag <> '''' THEN COALESCE(locktag_decode(g.locktag), '''') ELSE '''' END AS decoded
    FROM g
)
SELECT d.sessionid AS waiter_sessionid,
       d.block_sessionid AS holder_sessionid,
       d.event AS wait_event,
       d.lockmode AS waiter_mode,
       d.locktag AS locktag,
       d.decoded AS lock_decoded,
       COALESCE((SELECT n.nspname || ''.'' || c.relname
                   FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                  WHERE c.oid = CAST(NULLIF(substring(d.decoded from ''relation:([0-9]+)''), '''') AS oid)
                    AND substring(d.decoded from ''database:([0-9]+)'')
                        = (SELECT CAST(oid AS text) FROM pg_database WHERE datname = current_database())), '''') AS lock_object,
       d.unique_query_id AS waiter_sql_id,
       d.query AS waiter_query,
       d.samples AS samples,
       to_char(d.first_seen, ''YYYY-MM-DD HH24:MI:SS'') AS first_seen,
       to_char(d.last_seen, ''YYYY-MM-DD HH24:MI:SS'') AS last_seen
  FROM d
 ORDER BY d.samples DESC, d.sessionid
 LIMIT {{limit}};
', '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [lockwait.hist_sessions]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'lockwait.hist_sessions', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH s AS (
  SELECT a.sessionid, a.block_sessionid, a.state, a.event, a.unique_query_id, a.unique_query,
         a.application_name, a.client_addr, a.xact_start_time, a.sample_time
    FROM gs_asp a
   WHERE a.sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
     AND a.sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
), w AS (
  SELECT sessionid, block_sessionid FROM s
   WHERE block_sessionid IS NOT NULL AND block_sessionid <> 0
), ids AS (
  SELECT sessionid AS sid FROM w UNION SELECT block_sessionid FROM w
), r AS (
  SELECT s.sessionid, s.state, s.event, s.unique_query_id, s.unique_query,
         s.application_name, s.client_addr, s.xact_start_time, s.sample_time,
         row_number() OVER (PARTITION BY s.sessionid ORDER BY s.sample_time DESC) AS rn,
         count(*) OVER (PARTITION BY s.sessionid) AS samples
    FROM s
   WHERE s.sessionid IN (SELECT sid FROM ids)
)
SELECT r.sessionid AS sessionid,
       COALESCE(r.state, '''') AS state,
       COALESCE(r.event, '''') AS last_event,
       r.unique_query_id AS sql_id,
       substr(COALESCE(r.unique_query, ''''), 1, 300) AS query,
       COALESCE(r.application_name, '''') AS application_name,
       COALESCE(host(r.client_addr), '''') AS client_addr,
       COALESCE(to_char(r.xact_start_time, ''YYYY-MM-DD HH24:MI:SS''), '''') AS xact_start,
       r.samples AS samples
  FROM r
 WHERE r.rn = 1
 ORDER BY r.sessionid
 LIMIT {{limit}};
', '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [lockwait.hist_status]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'lockwait.hist_status', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH r AS (
  SELECT min(sample_time) AS lo, max(sample_time) AS hi FROM gs_asp
)
SELECT name AS item, setting AS value
  FROM pg_settings
 WHERE name IN (''enable_asp'', ''asp_sample_interval'', ''asp_flush_rate'', ''asp_retention_days'',
                ''asp_flush_mode'', ''asp_sample_num'')
UNION ALL
SELECT ''samples_in_window'', CAST(count(*) AS text)
  FROM gs_asp
 WHERE sample_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
   AND sample_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
UNION ALL
SELECT ''table_first'', COALESCE(to_char(r.lo, ''YYYY-MM-DD HH24:MI:SS''), '''') FROM r
UNION ALL
SELECT ''table_last'', COALESCE(to_char(r.hi, ''YYYY-MM-DD HH24:MI:SS''), '''') FROM r
UNION ALL
SELECT ''now'', to_char(now(), ''YYYY-MM-DD HH24:MI:SS'');
', '[{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [lockwait.pairs]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'lockwait.pairs', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT w.pid                         AS waiter_pid,
       COALESCE(w.sessionid, 0)      AS waiter_sessionid,
       w.mode                        AS waiter_mode,
       h.pid                         AS holder_pid,
       COALESCE(h.sessionid, 0)      AS holder_sessionid,
       h.mode                        AS holder_mode,
       w.locktype                    AS locktype,
       CASE WHEN c.relname IS NULL THEN '''' ELSE concat(n.nspname::text, ''.'', c.relname::text) END AS lock_object,
       COALESCE(w.locktag, '''')       AS locktag,
       round(date_part(''epoch'', clock_timestamp() - wa.query_start)::numeric, 1) AS waiter_wait_s,
       COALESCE(wa.usename::text, '''') AS waiter_user,
       COALESCE(wa.application_name, '''') AS waiter_app,
       COALESCE(substr(wa.query, 1, 300), '''')       AS waiter_query,
       COALESCE(ha.state, '''')        AS holder_state,
       COALESCE(ha.usename::text, '''') AS holder_user,
       COALESCE(ha.application_name, '''') AS holder_app,
       round(date_part(''epoch'', clock_timestamp() - ha.xact_start)::numeric, 1) AS holder_xact_age_s,
       COALESCE(substr(ha.query, 1, 300), '''')       AS holder_query
  FROM pg_locks w
  JOIN pg_locks h
    ON h.locktag = w.locktag AND h.granted AND h.pid <> w.pid
  LEFT JOIN pg_class c     ON c.oid = w.relation
  LEFT JOIN pg_namespace n ON n.oid = c.relnamespace
  LEFT JOIN pg_stat_activity wa ON wa.pid = w.pid
  LEFT JOIN pg_stat_activity ha ON ha.pid = h.pid
 WHERE w.granted = false
 ORDER BY waiter_wait_s DESC NULLS FIRST -- 未知时长（见上）排最前，不许沉底
 LIMIT {{limit}};
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [lockwait.root_clues]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'lockwait.root_clues', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH root AS (
    SELECT pid, sessionid, datname::text AS datname, usename::text AS usename,
           COALESCE(application_name::text, '''') AS app_name,
           COALESCE(host(client_addr), ''local'') AS client_ip,
           COALESCE(client_port, 0) AS client_port,
           COALESCE(state::text, '''') AS state,
           backend_start, xact_start, query_start, state_change,
           unique_sql_id, substr(COALESCE(query, ''''), 1, 200) AS cur_query
      FROM pg_stat_activity
     WHERE pid = {{pid}}
     LIMIT 1
)
SELECT ''session'' AS row_kind,
       r.pid::bigint AS id_val,
       r.app_name,
       r.client_ip,
       r.state,
       COALESCE(to_char(r.xact_start, ''YYYY-MM-DD HH24:MI:SS''), '''') AS ts_start,
       COALESCE(to_char(r.state_change, ''YYYY-MM-DD HH24:MI:SS''), '''') AS ts_end,
       COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - r.xact_start))::bigint, 0) AS dur_sec,
       r.cur_query AS detail
  FROM root r
UNION ALL
SELECT ''hist_sql'',
       h.unique_query_id::bigint,
       COALESCE(h.application_name::text, ''''),
       COALESCE(h.client_addr::text, ''''),
       CASE WHEN h.is_slow_sql THEN ''slow'' ELSE ''normal'' END,
       COALESCE(to_char(h.start_time, ''YYYY-MM-DD HH24:MI:SS''), ''''),
       COALESCE(to_char(h.finish_time, ''YYYY-MM-DD HH24:MI:SS''), ''''),
       round(h.db_time / 1000000.0)::bigint,
       substr(COALESCE(h.query, ''''), 1, 200)
  FROM dbe_perf.statement_history h
  JOIN root r ON h.session_id = r.sessionid
 WHERE r.xact_start IS NOT NULL
   AND h.start_time >= r.xact_start - interval ''5 seconds''
 ORDER BY 1 DESC, 6 DESC
 LIMIT {{limit}};
', '[{"key":"pid","value":"","type":"INTEGER","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [login.account_privs]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'login.account_privs', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT r.rolname::text AS rolname,
       CASE WHEN r.rolsuper THEN 1 ELSE 0 END AS is_super,
       CASE WHEN r.rolsystemadmin THEN 1 ELSE 0 END AS is_sysadmin,
       CASE WHEN r.rolmonitoradmin THEN 1 ELSE 0 END AS is_monadmin,
       CASE WHEN r.roloperatoradmin THEN 1 ELSE 0 END AS is_opradmin,
       CASE WHEN r.rolauditadmin THEN 1 ELSE 0 END AS is_auditadmin,
       CASE WHEN r.rolreplication THEN 1 ELSE 0 END AS is_replication,
       CASE WHEN has_schema_privilege(current_user, ''dbe_perf'', ''USAGE'') THEN 1 ELSE 0 END AS can_dbe_perf,
       CASE WHEN COALESCE((SELECT CASE WHEN has_schema_privilege(current_user, ''snapshot'', ''USAGE'') THEN 1 ELSE 0 END
                           FROM pg_namespace WHERE nspname = ''snapshot''), 0) = 1 THEN 1 ELSE 0 END AS can_snapshot,
       COALESCE((SELECT string_agg(g.rolname::text, '','' ORDER BY g.rolname)
                   FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid
                  WHERE m.member = r.oid), '''') AS member_of
  FROM pg_roles r
 WHERE r.rolname = current_user;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [login.current_db]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'login.current_db', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT current_database() AS db, current_user AS usr,
       (SELECT datcompatibility::text FROM pg_database WHERE datname = current_database()) AS compat,
       (SELECT setting FROM pg_settings WHERE name = ''lower_case_table_names'') AS lctn;
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [memanalyze.activity]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'memanalyze.activity', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT sessionid, pid, usename, application_name, state, query, unique_sql_id FROM pg_stat_activity;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [memanalyze.cols_bare]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'memanalyze.cols_bare', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT a.attname::text AS attname
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute a ON a.attrelid = c.oid
WHERE c.relname = ''{{relname}}'' AND n.nspname IN ({{schemas}})
  AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum;
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"relname","value":"","type":"STRING","autoAcquire":false},{"key":"schemas","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [memanalyze.cols_qualified]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'memanalyze.cols_qualified', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT a.attname::text AS attname
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute a ON a.attrelid = c.oid
WHERE n.nspname = ''{{schema}}'' AND c.relname = ''{{relname}}''
  AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum;
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"schema","value":"","type":"STRING","autoAcquire":false},{"key":"relname","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [memanalyze.context]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'memanalyze.context', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT contextname, sum(totalsize) AS totalsize,
       sum(freesize) AS freesize, sum(usedsize) AS usedsize
FROM (SELECT contextname, totalsize, freesize, usedsize FROM gs_session_memory_detail) t
GROUP BY contextname ORDER BY 4 DESC NULLS LAST
LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [memanalyze.gucs]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'memanalyze.gucs', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT name, setting
FROM pg_settings
WHERE name IN (
  ''max_process_memory'', ''shared_buffers'', ''work_mem'', ''maintenance_work_mem'',
  ''max_connections'', ''enable_memory_limit'', ''memory_tracking_mode'',
  ''use_workload_manager'', ''enable_resource_track'', ''resource_track_level'',
  ''resource_track_cost'', ''resource_track_duration'', ''enable_resource_record'',
  ''enable_dynamic_workload'', ''query_max_mem'', ''query_mem'')
ORDER BY name;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [memanalyze.instance]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'memanalyze.instance', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT memorytype, memorymbytes FROM gs_total_memory_detail;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [memanalyze.session]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'memanalyze.session', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT sessid, init_mem, used_mem, peak_mem FROM dbe_perf.session_memory
ORDER BY peak_mem DESC NULLS LAST LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [memanalyze.session_ctx_top]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'memanalyze.session_ctx_top', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT sessid, sesstype, contextname, parent, totalsize, usedsize, sess_total
FROM (SELECT sessid, sesstype, contextname, parent, totalsize, usedsize,
             sum(totalsize) OVER (PARTITION BY sessid) AS sess_total,
             row_number() OVER (PARTITION BY sessid ORDER BY totalsize DESC) AS rn
        FROM (SELECT sessid, sesstype, contextname, parent, totalsize, usedsize FROM gs_session_memory_detail) d) t
WHERE rn <= {{per_session}}
ORDER BY sess_total DESC, sessid, totalsize DESC
LIMIT {{limit}};
', '[{"key":"per_session","value":"","type":"INTEGER","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [memanalyze.sql_mem_history]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'memanalyze.sql_mem_history', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT unique_query_id AS queryid,
       user_name,
       start_time,
       ROUND(EXTRACT(EPOCH FROM (finish_time - start_time)) * 1000) AS duration_ms,
       used_memory,
       substr(query, 1, 300) AS query
  FROM dbe_perf.statement_history
 WHERE start_time > now() - interval ''1 day''
   AND used_memory > 0
 ORDER BY used_memory DESC
 LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [memanalyze.sql_sort_hash]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'memanalyze.sql_sort_hash', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT unique_sql_id::text AS unique_sql_id, user_name, n_calls,
       sort_count, sort_mem_used, sort_spill_size,
       hash_count, hash_mem_used, hash_spill_size,
       substr(query, 1, 300) AS query
  FROM (SELECT unique_sql_id,
               max(query) AS query,
               sum(n_calls) AS n_calls,
               sum(COALESCE(sort_count, 0)) AS sort_count,
               sum(COALESCE(sort_mem_used, 0)) AS sort_mem_used,
               sum(COALESCE(sort_spill_size, 0)) AS sort_spill_size,
               sum(COALESCE(hash_count, 0)) AS hash_count,
               sum(COALESCE(hash_mem_used, 0)) AS hash_mem_used,
               sum(COALESCE(hash_spill_size, 0)) AS hash_spill_size,
               CASE WHEN count(DISTINCT user_name) = 1 THEN max(user_name) END AS user_name
          FROM (SELECT unique_sql_id, user_name, query, n_calls, sort_count, sort_mem_used, sort_spill_size, hash_count, hash_mem_used, hash_spill_size FROM dbe_perf.statement) s
         GROUP BY unique_sql_id) t
 WHERE sort_mem_used + hash_mem_used + sort_spill_size + hash_spill_size > 0
 ORDER BY (sort_mem_used + hash_mem_used + sort_spill_size + hash_spill_size)::numeric / GREATEST(n_calls, 1) DESC
 LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [memanalyze.wlm_operator]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'memanalyze.wlm_operator', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT queryid, plan_node_id, plan_node_name, duration, NULL AS estimate_memory, NULL AS memory_used, max_peak_memory, average_peak_memory, NULL AS spill_size, warning FROM gs_wlm_operator_statistics
ORDER BY max_peak_memory DESC NULLS LAST LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [memanalyze.wlm_operator_hist]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'memanalyze.wlm_operator_hist', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT queryid, plan_node_id, plan_node_name, duration, NULL AS estimate_memory, NULL AS memory_used, max_peak_memory, average_peak_memory, NULL AS spill_size, warning FROM gs_wlm_operator_history
ORDER BY max_peak_memory DESC NULLS LAST LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [memanalyze.wlm_sql]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'memanalyze.wlm_sql', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT queryid, query, start_time, duration, estimate_memory, NULL AS used_memory, max_peak_memory, average_peak_memory, spill_info FROM gs_wlm_session_statistics
ORDER BY max_peak_memory DESC NULLS LAST LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [memanalyze.wlm_sql_hist]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'memanalyze.wlm_sql_hist', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT queryid, query, start_time, duration, estimate_memory, NULL AS used_memory, max_peak_memory, average_peak_memory, spill_info FROM gs_wlm_session_history
ORDER BY max_peak_memory DESC NULLS LAST LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [procinfo.key_gucs]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'procinfo.key_gucs', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT name, setting, COALESCE(unit, '''') AS unit
FROM pg_settings
WHERE name IN (
  ''work_mem'', ''maintenance_work_mem'', ''shared_buffers'',
  ''effective_cache_size'', ''random_page_cost'', ''seq_page_cost'',
  ''cpu_tuple_cost'', ''cpu_index_tuple_cost'', ''cpu_operator_cost'', ''block_size'',
  ''query_dop'',
  ''max_parallel_workers_per_gather'', ''from_collapse_limit'',
  ''join_collapse_limit'', ''geqo_threshold'', ''default_statistics_target'')
ORDER BY name;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [procinfo.locate_context]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'procinfo.locate_context', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT current_database() AS db, current_user AS usr,
       (SELECT string_agg(datname, '', '' ORDER BY datname) FROM pg_database WHERE NOT datistemplate) AS databases;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [procinfo.locate_schema]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'procinfo.locate_schema', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT n.nspname::text AS nspname, CASE WHEN pg_catalog.has_schema_privilege(n.oid, ''USAGE'') THEN 1 ELSE 0 END AS usage
FROM pg_namespace n
WHERE n.nspname = ''{{schema}}'';
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"schema","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [procinfo.locate_search]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'procinfo.locate_search', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT ''proc'' AS kind, n.nspname::text AS nspname, COALESCE(k.pkgname::text, '''') AS pkgname, p.proname::text AS proname
FROM pg_proc p
LEFT JOIN pg_namespace n ON n.oid = p.pronamespace
LEFT JOIN gs_package k ON k.oid = p.propackageid
WHERE lower(p.proname::text) LIKE lower(''%{{name}}%'')
  AND (n.nspname IS NULL OR (n.nspname NOT LIKE ''pg_%'' AND n.nspname NOT LIKE ''dbe_%''
       AND n.nspname NOT IN (''information_schema'', ''pkg_service'', ''pkg_util'', ''sqladvisor'', ''db4ai'',
                             ''snapshot'', ''blockchain'', ''cstore'', ''pmk'', ''coverage'')))
UNION ALL
SELECT ''package'' AS kind, n.nspname::text AS nspname, k.pkgname::text AS pkgname, '''' AS proname
FROM gs_package k
LEFT JOIN pg_namespace n ON n.oid = k.pkgnamespace
WHERE COALESCE(length(''{{package}}''), 0) > 0 AND lower(k.pkgname::text) LIKE lower(''%{{package}}%'')
ORDER BY 1, 2, 3, 4
LIMIT 40;
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"name","value":"","type":"STRING","autoAcquire":false},{"key":"package","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [procinfo.proc_def]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'procinfo.proc_def', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT n.nspname::text AS nspname, p.proname::text AS proname, l.lanname::text AS lanname, p.prosrc,
       pg_catalog.pg_get_function_arguments(p.oid) AS args,
       COALESCE(k.pkgname::text, '''') AS package
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
JOIN pg_language l ON l.oid = p.prolang
LEFT JOIN gs_package k ON k.oid = p.propackageid
WHERE p.proname = ''{{name}}''
  AND (''{{schema}}'' IS NULL OR ''{{schema}}'' = '''' OR n.nspname = ''{{schema}}'')
  AND (''{{package}}'' IS NULL OR ''{{package}}'' = '''' OR k.pkgname = ''{{package}}'')
ORDER BY (n.nspname = ''public'') DESC, n.nspname, k.pkgname
LIMIT 5;
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"name","value":"","type":"STRING","autoAcquire":false},{"key":"schema","value":"","type":"STRING","autoAcquire":false},{"key":"package","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [procinfo.source_adm]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'procinfo.source_adm', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT owner, name, type, line, text
FROM pg_catalog.adm_source
WHERE lower(name) = lower(''{{name}}'')
  AND lower(type) IN (''procedure'', ''function'', ''package body'')
ORDER BY owner, type, line
LIMIT 20001;
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"name","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [proctune.column_stats]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'proctune.column_stats', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT schemaname::text AS schemaname, tablename::text AS tablename, attname::text AS attname, n_distinct, null_frac, avg_width, correlation,
       COALESCE(most_common_vals::text, '''') AS most_common_vals,
       COALESCE(most_common_freqs::text, '''') AS most_common_freqs,
       COALESCE(histogram_bounds::text, '''') AS histogram_bounds
FROM pg_stats
WHERE tablename IN ({{names}});
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"names","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [proctune.db_version]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'proctune.db_version', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT version() AS version;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [proctune.indexes]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'proctune.indexes', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT n.nspname::text AS schema_name, t.relname::text AS table_name, i.relname::text AS index_name,
       CASE WHEN ix.indisunique THEN 1 ELSE 0 END AS indisunique,
       CASE WHEN ix.indisprimary THEN 1 ELSE 0 END AS indisprimary,
       pg_get_indexdef(ix.indexrelid) AS index_def
FROM pg_class t
JOIN pg_index ix ON t.oid = ix.indrelid
JOIN pg_class i ON i.oid = ix.indexrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
WHERE t.relname IN ({{names}});
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"names","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [proctune.key_gucs]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'proctune.key_gucs', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT name, setting, COALESCE(unit, '''') AS unit
FROM pg_settings
WHERE name IN (
  ''work_mem'', ''maintenance_work_mem'', ''shared_buffers'',
  ''effective_cache_size'', ''random_page_cost'', ''seq_page_cost'',
  ''cpu_tuple_cost'', ''cpu_index_tuple_cost'', ''cpu_operator_cost'', ''block_size'',
  ''query_dop'',
  ''max_parallel_workers_per_gather'', ''from_collapse_limit'',
  ''join_collapse_limit'', ''geqo_threshold'', ''default_statistics_target'')
ORDER BY name;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [proctune.locate_context]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'proctune.locate_context', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT current_database() AS db, current_user AS usr,
       (SELECT string_agg(datname, '', '' ORDER BY datname) FROM pg_database WHERE NOT datistemplate) AS databases;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [proctune.locate_schema]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'proctune.locate_schema', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT n.nspname::text AS nspname, CASE WHEN pg_catalog.has_schema_privilege(n.oid, ''USAGE'') THEN 1 ELSE 0 END AS usage
FROM pg_namespace n
WHERE n.nspname = ''{{schema}}'';
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"schema","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [proctune.locate_search]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'proctune.locate_search', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT ''proc'' AS kind, n.nspname::text AS nspname, COALESCE(k.pkgname::text, '''') AS pkgname, p.proname::text AS proname
FROM pg_proc p
LEFT JOIN pg_namespace n ON n.oid = p.pronamespace
LEFT JOIN gs_package k ON k.oid = p.propackageid
WHERE lower(p.proname::text) LIKE lower(''%{{name}}%'')
  AND (n.nspname IS NULL OR (n.nspname NOT LIKE ''pg_%'' AND n.nspname NOT LIKE ''dbe_%''
       AND n.nspname NOT IN (''information_schema'', ''pkg_service'', ''pkg_util'', ''sqladvisor'', ''db4ai'',
                             ''snapshot'', ''blockchain'', ''cstore'', ''pmk'', ''coverage'')))
UNION ALL
SELECT ''package'' AS kind, n.nspname::text AS nspname, k.pkgname::text AS pkgname, '''' AS proname
FROM gs_package k
LEFT JOIN pg_namespace n ON n.oid = k.pkgnamespace
WHERE COALESCE(length(''{{package}}''), 0) > 0 AND lower(k.pkgname::text) LIKE lower(''%{{package}}%'')
ORDER BY 1, 2, 3, 4
LIMIT 40;
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"name","value":"","type":"STRING","autoAcquire":false},{"key":"package","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [proctune.plan_text]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'proctune.plan_text', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'EXPLAIN (ANALYZE false, BUFFERS false, FORMAT TEXT) {{sql}}
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"sql","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [proctune.plan_text_analyze]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'proctune.plan_text_analyze', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'EXPLAIN (ANALYZE false, BUFFERS false, FORMAT TEXT) {{sql}}
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"sql","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [proctune.proc_def]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'proctune.proc_def', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT n.nspname::text AS nspname, p.proname::text AS proname, l.lanname::text AS lanname, p.prosrc,
       pg_catalog.pg_get_function_arguments(p.oid) AS args,
       COALESCE(k.pkgname::text, '''') AS package
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
JOIN pg_language l ON l.oid = p.prolang
LEFT JOIN gs_package k ON k.oid = p.propackageid
WHERE p.proname = ''{{name}}''
  AND (''{{schema}}'' IS NULL OR ''{{schema}}'' = '''' OR n.nspname = ''{{schema}}'')
  AND (''{{package}}'' IS NULL OR ''{{package}}'' = '''' OR k.pkgname = ''{{package}}'')
ORDER BY (n.nspname = ''public'') DESC, n.nspname, k.pkgname
LIMIT 5;
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"name","value":"","type":"STRING","autoAcquire":false},{"key":"schema","value":"","type":"STRING","autoAcquire":false},{"key":"package","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [proctune.source_adm]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'proctune.source_adm', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT owner, name, type, line, text
FROM pg_catalog.adm_source
WHERE lower(name) = lower(''{{name}}'')
  AND lower(type) IN (''procedure'', ''function'', ''package body'')
ORDER BY owner, type, line
LIMIT 20001;
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"name","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [proctune.sql_from_history]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'proctune.sql_from_history', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT schema_name, query
FROM dbe_perf.statement_history
WHERE unique_query_id = {{sid}}
  AND query NOT LIKE ''/* missing SQL statement%''
ORDER BY start_time DESC
LIMIT 1;
', '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [proctune.sql_from_statement]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'proctune.sql_from_statement', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT query, user_name FROM dbe_perf.statement
WHERE unique_sql_id = {{sid}}
  AND query IS NOT NULL
  AND LENGTH(TRIM(query)) > 0
LIMIT 1;
', '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [proctune.tables]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'proctune.tables', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT n.nspname::text AS nspname, c.relname::text AS relname, c.relpages,
       c.reltuples::bigint AS reltuples,
       pg_relation_size(c.oid) / current_setting(''block_size'')::bigint AS curpages,
       c.relkind::text AS relkind,
       pg_total_relation_size(c.oid) / 1024.0 / 1024.0 AS size_mb
FROM pg_class c
LEFT JOIN pg_namespace n ON c.relnamespace = n.oid
WHERE c.relname IN ({{names}}) AND c.relkind IN (''r'',''v'',''p'',''m'');
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"names","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [slowsql.slow_sql]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'slowsql.slow_sql', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT
  unique_sql_id::text,
  LEFT(REGEXP_REPLACE(query, ''\s+'', '' '', ''g''), 180) AS query,
  n_calls AS calls,
  ROUND((total_elapse_time/NULLIF(n_calls,0))/1000::numeric, 2) AS avg_ms,
  ROUND(total_elapse_time/1000000::numeric, 2) AS total_sec,
  ROUND(cpu_time/1000000::numeric, 2) AS cpu_sec,
  n_returned_rows AS rows,
  user_name
FROM dbe_perf.statement
WHERE (total_elapse_time/NULLIF(n_calls,0))/1000 > {{threshold_ms}}
  AND n_calls > 0 AND last_updated >= CAST(''{{begin_time}}'' AS TIMESTAMP)
ORDER BY total_elapse_time/NULLIF(n_calls,0) DESC
LIMIT {{limit}};
', '[{"key":"threshold_ms","value":"","type":"INTEGER","autoAcquire":false},{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqlfetch.from_history]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqlfetch.from_history', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT schema_name, query
FROM dbe_perf.statement_history
WHERE unique_query_id = {{sid}}
  AND query NOT LIKE ''/* missing SQL statement%''
ORDER BY start_time DESC
LIMIT 1;
', '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqlfetch.from_statement]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqlfetch.from_statement', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT query, user_name FROM dbe_perf.statement
WHERE unique_sql_id = {{sid}}
  AND query IS NOT NULL
  AND LENGTH(TRIM(query)) > 0
LIMIT 1;
', '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqlreview.from_history]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqlreview.from_history', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT schema_name, query
FROM dbe_perf.statement_history
WHERE unique_query_id = {{sid}}
  AND query NOT LIKE ''/* missing SQL statement%''
ORDER BY start_time DESC
LIMIT 1;
', '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqlreview.from_statement]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqlreview.from_statement', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT query, user_name FROM dbe_perf.statement
WHERE unique_sql_id = {{sid}}
  AND query IS NOT NULL
  AND LENGTH(TRIM(query)) > 0
LIMIT 1;
', '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqlreview.indexes]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqlreview.indexes', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT
  n.nspname::text                                              AS schema,
  t.relname::text                                              AS "table",
  i.relname::text                                              AS name,
  COALESCE((SELECT array_to_string(array_agg(a.attname::text
                     ORDER BY position(concat('' '', a.attnum::text, '' '') IN concat('' '', ix.indkey::text, '' ''))), '','')
              FROM pg_attribute a
             WHERE a.attrelid = t.oid AND a.attnum > 0
               AND position(concat('' '', a.attnum::text, '' '') IN concat('' '', ix.indkey::text, '' '')) > 0), '''') AS columns,
  CASE WHEN ix.indisunique THEN 1 ELSE 0 END                   AS is_unique,
  CASE WHEN ix.indisprimary THEN 1 ELSE 0 END                  AS is_primary,
  COALESCE(s.idx_scan, 0)                                      AS scans
FROM pg_index ix
JOIN pg_class i     ON i.oid = ix.indexrelid
JOIN pg_class t     ON t.oid = ix.indrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
LEFT JOIN pg_stat_user_indexes s ON s.indexrelid = ix.indexrelid
WHERE n.nspname = ''{{schema}}''
ORDER BY t.relname, i.relname;
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"schema","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqlreview.tables]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqlreview.tables', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT
  n.nspname::text                                              AS schema,
  c.relname::text                                              AS "table",
  CASE WHEN EXISTS (SELECT 1 FROM pg_constraint pk
                    WHERE pk.conrelid = c.oid AND pk.contype = ''p'')
       THEN 1 ELSE 0 END                                       AS has_pk,
  COALESCE((SELECT array_to_string(array_agg(fk.conname::text), '','')
              FROM pg_constraint fk
             WHERE fk.conrelid = c.oid AND fk.contype = ''f''), '''') AS fks,
  COALESCE((SELECT array_to_string(array_agg(a.attname::text ORDER BY a.attnum), '','')
              FROM pg_attribute a
             WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped), '''') AS columns
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = ''r'' AND n.nspname = ''{{schema}}''
ORDER BY c.relname;
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"schema","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqlreview.top_sql]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqlreview.top_sql', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT unique_sql_id::text, query
FROM dbe_perf.statement
WHERE n_calls > 0 AND query IS NOT NULL AND LENGTH(TRIM(query)) > 0
ORDER BY total_elapse_time DESC
LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqltune.column_stats]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqltune.column_stats', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT schemaname::text AS schemaname, tablename::text AS tablename, attname::text AS attname, n_distinct, null_frac, avg_width, correlation,
       COALESCE(most_common_vals::text, '''') AS most_common_vals,
       COALESCE(most_common_freqs::text, '''') AS most_common_freqs,
       COALESCE(histogram_bounds::text, '''') AS histogram_bounds
FROM pg_stats
WHERE tablename IN ({{names}});
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"names","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqltune.column_types]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqltune.column_types', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT n.nspname::text AS schema_name, c.relname::text AS table_name,
       a.attname::text AS attname, format_type(a.atttypid, NULL) AS type_name
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relname IN ({{tables}})
  AND a.attname IN ({{columns}})
  AND a.attnum > 0 AND NOT a.attisdropped
  AND c.relkind IN (''r'',''v'',''p'',''m'')
  AND n.nspname NOT IN (''pg_catalog'',''information_schema'');
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"tables","value":"","type":"STRING","autoAcquire":false},{"key":"columns","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqltune.exec_history]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqltune.exec_history', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT hour, runs, avg_ms, max_ms, plan_sig,
       CASE WHEN prev_sig IS NULL OR prev_sig <> plan_sig THEN query_plan END AS query_plan
  FROM (SELECT hour, runs, avg_ms, max_ms, plan_sig, query_plan,
               lag(plan_sig) OVER (ORDER BY hour) AS prev_sig
          FROM (SELECT to_char(hour, ''YYYY-MM-DD HH24:MI'') AS hour, runs,
                       round(avg_us / 1000.0, 1) AS avg_ms,
                       round(max_us / 1000.0, 1) AS max_ms,
                       CASE WHEN coalesce(query_plan, '''') = '''' THEN NULL
                            ELSE md5(regexp_replace(regexp_replace(query_plan, ''\((cost|actual)[^)]*\)'', '''', ''g''),
                                                    ''[0-9]'', '''', ''g'')) END AS plan_sig,
                       query_plan
                  FROM (SELECT date_trunc(''hour'', start_time) AS hour, query_plan,
                               row_number() OVER (PARTITION BY date_trunc(''hour'', start_time)
                                                  ORDER BY (coalesce(query_plan, '''') = ''''), start_time DESC) AS rn,
                               count(*) OVER (PARTITION BY date_trunc(''hour'', start_time)) AS runs,
                               avg(db_time) OVER (PARTITION BY date_trunc(''hour'', start_time)) AS avg_us,
                               max(db_time) OVER (PARTITION BY date_trunc(''hour'', start_time)) AS max_us
                          FROM dbe_perf.statement_history
                         WHERE unique_query_id = {{sid}}
                           AND start_time >= now() - {{days}} * INTERVAL ''1 day'') r
                 WHERE rn = 1) a) b
 ORDER BY hour;
', '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false},{"key":"days","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqltune.from_history]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqltune.from_history', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT schema_name, query
FROM dbe_perf.statement_history
WHERE unique_query_id = {{sid}}
  AND query NOT LIKE ''/* missing SQL statement%''
ORDER BY start_time DESC
LIMIT 1;
', '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqltune.from_statement]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqltune.from_statement', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT query, user_name FROM dbe_perf.statement
WHERE unique_sql_id = {{sid}}
  AND query IS NOT NULL
  AND LENGTH(TRIM(query)) > 0
LIMIT 1;
', '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqltune.indexes]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqltune.indexes', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT n.nspname::text AS schema_name, t.relname::text AS table_name,
       i.relname::text AS index_name,
       CASE WHEN ix.indisunique THEN 1 ELSE 0 END AS indisunique,
       CASE WHEN ix.indisprimary THEN 1 ELSE 0 END AS indisprimary,
       i.relpages AS index_relpages,
       i.reltuples::bigint AS index_reltuples,
       pg_get_indexdef(ix.indexrelid) AS index_def
FROM pg_class t
JOIN pg_index ix ON t.oid = ix.indrelid
JOIN pg_class i ON i.oid = ix.indexrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
WHERE t.relname IN ({{names}});
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"names","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqltune.key_gucs]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqltune.key_gucs', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT name, setting, COALESCE(unit, '''') AS unit
FROM pg_settings
WHERE name IN (
  ''work_mem'', ''maintenance_work_mem'', ''shared_buffers'',
  ''effective_cache_size'', ''random_page_cost'', ''seq_page_cost'',
  ''cpu_tuple_cost'', ''cpu_index_tuple_cost'', ''cpu_operator_cost'', ''block_size'',
  ''query_dop'',
  ''max_parallel_workers_per_gather'', ''from_collapse_limit'',
  ''join_collapse_limit'', ''geqo_threshold'', ''default_statistics_target'')
ORDER BY name;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqltune.plan_json]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqltune.plan_json', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'EXPLAIN (ANALYZE false, BUFFERS false, FORMAT JSON) {{sql}}
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"sql","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqltune.plan_text]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqltune.plan_text', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'EXPLAIN (ANALYZE false, BUFFERS false, FORMAT TEXT) {{sql}}
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"sql","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqltune.plan_text_analyze]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqltune.plan_text_analyze', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'EXPLAIN (ANALYZE false, BUFFERS false, FORMAT TEXT) {{sql}}
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"sql","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqltune.plan_yaml]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqltune.plan_yaml', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'EXPLAIN (ANALYZE false, BUFFERS false, FORMAT YAML) {{sql}}
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"sql","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqltune.stat_now]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqltune.stat_now', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT sum(n_calls) AS calls,
       round(sum(total_elapse_time) / 1000.0, 1) AS total_ms,
       round(sum(total_elapse_time) / 1000.0 / nullif(sum(n_calls), 0), 1) AS avg_ms,
       round(max(max_elapse_time) / 1000.0, 1) AS max_ms,
       round(min(nullif(min_elapse_time, 0)) / 1000.0, 1) AS min_ms,
       round(sum(cpu_time) / 1000.0, 1) AS cpu_ms,
       round(sum(data_io_time) / 1000.0, 1) AS io_ms,
       sum(n_returned_rows) AS returned_rows
  FROM dbe_perf.statement
 WHERE unique_sql_id = {{sid}};
', '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqltune.stat_trend]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqltune.stat_trend', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT s.snapshot_id,
       to_char(s.start_ts, ''YYYY-MM-DD HH24:MI:SS'') AS snap_ts,
       sum(t.snap_n_calls) AS calls,
       sum(t.snap_total_elapse_time) AS total_us
  FROM snapshot.snap_summary_statement t
  JOIN snapshot.snapshot s ON s.snapshot_id = t.snapshot_id
 WHERE t.snap_unique_sql_id = {{sid}}
   AND s.start_ts >= now() - {{days}} * INTERVAL ''1 day''
 GROUP BY s.snapshot_id, s.start_ts
 ORDER BY s.snapshot_id;
', '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false},{"key":"days","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqltune.stats_freshness]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqltune.stats_freshness', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT schemaname::text AS schemaname, relname::text AS relname,
       n_live_tup, n_dead_tup,
       COALESCE(to_char(last_analyze, ''YYYY-MM-DD HH24:MI:SS''), ''never'') AS last_analyze,
       COALESCE(to_char(last_autoanalyze, ''YYYY-MM-DD HH24:MI:SS''), ''never'') AS last_autoanalyze,
       analyze_count, autoanalyze_count
FROM pg_stat_user_tables
WHERE relname IN ({{names}});
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"names","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqltune.tables]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqltune.tables', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT n.nspname::text AS nspname, c.relname::text AS relname, c.relpages,
       c.reltuples::bigint AS reltuples,
       pg_relation_size(c.oid) / current_setting(''block_size'')::bigint AS curpages,
       c.relkind::text AS relkind,
       pg_total_relation_size(c.oid) / 1024.0 / 1024.0 AS size_mb
FROM pg_class c
LEFT JOIN pg_namespace n ON c.relnamespace = n.oid
WHERE c.relname IN ({{names}}) AND c.relkind IN (''r'',''v'',''p'',''m'');
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"names","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [sqltune.version]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'sqltune.version', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT version() AS version;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [topproc.top_procs]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'topproc.top_procs', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT n.nspname::text AS nspname, p.proname::text AS proname, s.calls,
       ROUND(s.total_time::numeric, 2) AS total_ms,
       ROUND(s.self_time::numeric, 2) AS self_ms
FROM pg_stat_user_functions s
JOIN pg_proc p ON p.oid = s.funcid
JOIN pg_namespace n ON n.oid = p.pronamespace
ORDER BY {{order}} NULLS LAST
LIMIT {{limit}};
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"order","value":"","type":"STRING","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [topsql.snap_statement]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'topsql.snap_statement', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT
  snap_unique_sql_id::text AS unique_sql_id,
  LEFT(REGEXP_REPLACE(COALESCE(NULLIF(REGEXP_REPLACE(max(snap_query), ''^(\s*(--[^\n]*(\n|$)|/\*([^*]|\*+[^*/])*\*+/))+\s*'', ''''), ''''), max(snap_query)),
                     ''\s+'', '' '', ''g''), 80) AS query,
  sum(snap_n_calls) AS calls,
  ROUND(sum(snap_total_elapse_time)/1000000::numeric, 2) AS total_sec,
  ROUND((sum(snap_total_elapse_time)/NULLIF(sum(snap_n_calls),0))/1000::numeric, 2) AS avg_ms,
  sum(snap_n_returned_rows) AS rows,
  ROUND(sum(snap_cpu_time)/1000000::numeric, 2) AS cpu_sec,
  ROUND(sum(snap_data_io_time)/1000000::numeric, 2) AS io_sec,
  json_agg(json_build_array(snap_node_name, snap_user_name, snap_n_calls, snap_total_elapse_time,
                            snap_n_returned_rows, snap_cpu_time, snap_data_io_time))::text AS participant_counters
FROM snapshot.snap_summary_statement
WHERE snapshot_id = {{snap}}
GROUP BY snap_unique_sql_id
HAVING sum(snap_n_calls) > 0
ORDER BY sum(snap_total_elapse_time) DESC
LIMIT {{limit}};
', '[{"key":"snap","value":"","type":"INTEGER","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [topsql.top_sql]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'topsql.top_sql', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT
  unique_sql_id::text,
  LEFT(REGEXP_REPLACE(COALESCE(NULLIF(REGEXP_REPLACE(query, ''^(\s*(--[^\n]*(\n|$)|/\*([^*]|\*+[^*/])*\*+/))+\s*'', ''''), ''''), query),
                     ''\s+'', '' '', ''g''), 80) AS query,
  n_calls AS calls,
  ROUND(total_elapse_time/1000000::numeric, 2) AS total_sec,
  ROUND((total_elapse_time/NULLIF(n_calls,0))/1000::numeric, 2) AS avg_ms,
  n_returned_rows AS rows,
  ROUND(cpu_time/1000000::numeric, 2) AS cpu_sec,
  ROUND(data_io_time/1000000::numeric, 2) AS io_sec,
  n_tuples_written AS rows_written,
  user_name, participant_counters
FROM (SELECT unique_sql_id,
             max(query)             AS query,
             sum(n_calls)           AS n_calls,
             sum(total_elapse_time) AS total_elapse_time,
             sum(n_returned_rows)   AS n_returned_rows,
             sum(n_blocks_hit)      AS n_blocks_hit,
             sum(n_blocks_fetched)  AS n_blocks_fetched,
             sum(cpu_time)          AS cpu_time,
             sum(data_io_time)      AS data_io_time,
             sum(n_tuples_inserted + n_tuples_updated + n_tuples_deleted) AS n_tuples_written,
             CASE WHEN count(DISTINCT user_name) = 1 THEN max(user_name) END AS user_name,
             json_agg(json_build_array(node_name, user_name, n_calls, total_elapse_time,
                                       n_returned_rows, cpu_time, data_io_time))::text AS participant_counters
        FROM dbe_perf.statement
       GROUP BY unique_sql_id) s
WHERE n_calls > 0
ORDER BY {{order}}
LIMIT {{limit}};
', '[{"key":"order","value":"","type":"STRING","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [vacuum.autovac_settings]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'vacuum.autovac_settings', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT name, setting
  FROM pg_settings
 WHERE name LIKE ''autovacuum%'' OR name LIKE ''vacuum_cost%''
 ORDER BY name;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [vacuum.autovac_workers]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'vacuum.autovac_workers', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT pid,
       COALESCE(sessionid,0) AS sessionid,
       EXTRACT(EPOCH FROM (now()-xact_start)) AS xact_age_s,
       COALESCE(query,'''') AS query
  FROM pg_stat_activity
 WHERE query LIKE ''autovacuum:%'';
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [vacuum.bloat_estimate]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'vacuum.bloat_estimate', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT n.nspname::text AS schema,
       c.relname::text AS "table",
       c.relpages::bigint                       AS relpages,
       (pg_relation_size(c.oid) / 8192)::bigint AS real_pages,
       c.reltuples::bigint                      AS reltuples,
       pg_relation_size(c.oid)::bigint          AS real_bytes,
       (SELECT sum(s.avg_width)
          FROM pg_stats s
         WHERE s.schemaname = n.nspname AND s.tablename = c.relname) AS avg_row_width
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind = ''r''
   AND n.nspname NOT IN (''pg_catalog'',''information_schema'',''snapshot'',''dbe_perf'',
                         ''dbe_pldeveloper'',''cstore'',''pg_toast'')
   AND pg_relation_size(c.oid) > 8192 * 128
 ORDER BY pg_relation_size(c.oid) DESC
 LIMIT {{limit}};
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [vacuum.dead_tuples]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'vacuum.dead_tuples', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT n.nspname::text AS schema,
       t.relname::text AS "table",
       t.n_live_tup AS n_live_tup,
       t.n_dead_tup AS n_dead_tup,
       c.reltuples AS reltuples,
       pg_total_relation_size(c.oid) AS table_bytes,
       date_part(''epoch'', clock_timestamp() - t.last_autovacuum) AS last_autovacuum_age_s,
       date_part(''epoch'', clock_timestamp() - t.last_vacuum) AS last_vacuum_age_s,
       t.vacuum_count AS vacuum_count,
       t.autovacuum_count AS autovacuum_count,
       t.n_tup_upd AS n_tup_upd,
       t.n_tup_hot_upd AS n_tup_hot_upd,
       t.n_tup_del AS n_tup_del,
       CASE WHEN ''autovacuum_enabled=false'' = ANY(c.reloptions) THEN 0 ELSE 1 END AS autovac_enabled,
       COALESCE(array_to_string(c.reloptions, '',''), '''') AS reloptions
  FROM pg_stat_user_tables t
  JOIN pg_class c ON c.oid = t.relid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname NOT IN (''pg_catalog'',''information_schema'',''snapshot'',''dbe_perf'',''dbe_pldeveloper'',''cstore'')
 ORDER BY t.n_dead_tup DESC
 LIMIT {{limit}};
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [vacuum.freeze_age]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'vacuum.freeze_age', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT d.datname,
       (txid_snapshot_xmin(txid_current_snapshot())
        - d.datfrozenxid64::text::numeric)::bigint      AS freeze_age,
       (SELECT setting::numeric FROM pg_settings
         WHERE name = ''autovacuum_freeze_max_age'')::bigint AS max_age,
       (SELECT setting FROM pg_settings
         WHERE name = ''vacuum_freeze_table_age'')         AS freeze_table_age
  FROM pg_database d
 WHERE d.datallowconn
 ORDER BY freeze_age DESC;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [vacuum.kernel_info]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'vacuum.kernel_info', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT node_name, module, name, value
  FROM gs_get_kernel_info();
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [vacuum.oldest_xmin]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'vacuum.oldest_xmin', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT ''long_xact'' AS source,
       CAST(pid AS text) AS identifier,
       EXTRACT(EPOCH FROM (now()-xact_start)) AS xmin_age_s,
       ''usename='' || COALESCE(usename,'''') || '' state='' || COALESCE(state,'''') ||
         '' query='' || COALESCE(substr(query,1,200),'''') AS detail
  FROM pg_stat_activity
 WHERE xact_start IS NOT NULL
   AND state IN (''active'',''idle in transaction'')
   AND client_port IS NOT NULL
   AND pid <> pg_backend_pid()
UNION ALL
SELECT ''prepared_xact'' AS source,
       gid AS identifier,
       EXTRACT(EPOCH FROM (now()-prepared)) AS xmin_age_s,
       ''owner='' || COALESCE(owner,'''') || '' database='' || COALESCE(database,'''') AS detail
  FROM pg_prepared_xacts
UNION ALL
SELECT ''replication_slot'' AS source,
       slot_name AS identifier,
       CAST(NULL AS double precision) AS xmin_age_s,
       ''xmin='' || COALESCE(CAST(xmin AS text),'''') ||
         '' catalog_xmin='' || COALESCE(CAST(catalog_xmin AS text),'''') ||
         '' active='' || CAST(active AS text) AS detail
  FROM pg_replication_slots
 WHERE xmin IS NOT NULL OR catalog_xmin IS NOT NULL
ORDER BY xmin_age_s DESC NULLS FIRST;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [vacuum.table_freeze_age]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'vacuum.table_freeze_age', 'appbusiness', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH cur AS (
    SELECT txid_snapshot_xmin(txid_current_snapshot())::numeric AS xmin_now,
           (SELECT setting::numeric FROM pg_settings
             WHERE name = ''autovacuum_freeze_max_age'') AS max_age
),
units AS (
    SELECT c.oid AS rel_oid,
           c.oid AS part_oid,
           0 AS part_level,
           n.nspname::text AS schema_name,
           c.relname::text AS table_name,
           ''''::text AS partition_name,
           CASE WHEN c.parttype IN (''p'', ''s'') THEN 1 ELSE 0 END AS is_partitioned,
           CASE WHEN t.oid IS NULL
                  OR c.relfrozenxid64::text::numeric <= t.relfrozenxid64::text::numeric
                THEN c.relfrozenxid64::text::numeric
                ELSE t.relfrozenxid64::text::numeric END AS frozen
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
      LEFT JOIN pg_class t ON t.oid = c.reltoastrelid
     WHERE c.relkind IN (''r'', ''m'')
       AND c.relpersistence <> ''g''
    UNION ALL
    SELECT c.oid AS rel_oid,
           p.oid AS part_oid,
           1 AS part_level,
           n.nspname::text AS schema_name,
           c.relname::text AS table_name,
           p.relname::text AS partition_name,
           0 AS is_partitioned,
           CASE WHEN t.oid IS NULL
                  OR p.relfrozenxid64::text::numeric <= t.relfrozenxid64::text::numeric
                THEN p.relfrozenxid64::text::numeric
                ELSE t.relfrozenxid64::text::numeric END AS frozen
      FROM pg_partition p
      JOIN pg_class c ON c.oid = p.parentid
      JOIN pg_namespace n ON n.oid = c.relnamespace
      LEFT JOIN pg_class t ON t.oid = p.reltoastrelid
     WHERE p.parttype = ''p''
       AND c.parttype = ''p''
    UNION ALL
    SELECT c.oid AS rel_oid,
           s.oid AS part_oid,
           2 AS part_level,
           n.nspname::text AS schema_name,
           c.relname::text AS table_name,
           concat(pp.relname::text, ''/'', s.relname::text) AS partition_name,
           0 AS is_partitioned,
           CASE WHEN t.oid IS NULL
                  OR s.relfrozenxid64::text::numeric <= t.relfrozenxid64::text::numeric
                THEN s.relfrozenxid64::text::numeric
                ELSE t.relfrozenxid64::text::numeric END AS frozen
      FROM pg_partition s
      JOIN pg_partition pp ON pp.oid = s.parentid
      JOIN pg_class c ON c.oid = pp.parentid
      JOIN pg_namespace n ON n.oid = c.relnamespace
      LEFT JOIN pg_class t ON t.oid = s.reltoastrelid
     WHERE s.parttype = ''s''
       AND pp.parttype = ''p''
       AND c.parttype = ''s''
),
ranked AS (
    SELECT u.rel_oid, u.part_oid, u.part_level, u.schema_name, u.table_name, u.partition_name,
           u.is_partitioned, cur.xmin_now - u.frozen AS xid_age, cur.max_age
      FROM units u CROSS JOIN cur
     WHERE u.frozen >= 3
     ORDER BY xid_age DESC
     LIMIT {{limit}}
)
SELECT current_database()::text AS db,
       r.schema_name,
       r.table_name,
       r.partition_name,
       r.part_level,
       r.is_partitioned,
       r.xid_age::bigint AS freeze_age,
       r.max_age::bigint AS max_age,
       CASE WHEN r.part_level = 0 THEN pg_relation_size(r.rel_oid)
            ELSE pg_partition_size(r.rel_oid, r.part_oid) END AS table_bytes,
       date_part(''epoch'', clock_timestamp() - st.last_vacuum) AS last_vacuum_age_s,
       date_part(''epoch'', clock_timestamp() - st.last_autovacuum) AS last_autovacuum_age_s,
       COALESCE(array_to_string(c.reloptions, '',''), '''') AS reloptions
  FROM ranked r
  JOIN pg_class c ON c.oid = r.rel_oid
  LEFT JOIN pg_stat_all_tables st ON st.relid = r.rel_oid
 ORDER BY freeze_age DESC;
', '[{"key":"dbName","value":"","type":"String","autoAcquire":false},{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [vacuum.xid_lag]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'vacuum.xid_lag', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT n.node_name AS node,
       gs_txid_oldestxmin()::text AS oldest_xmin,
       n.next_xid::text AS next_xid
  FROM gs_get_next_xid_csn() n;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [vacuum.xmin_holder]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'vacuum.xmin_holder', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT r.pid::text AS xact_id,
       r.xmin::text AS xmin,
       (r.xmin::text = gs_txid_oldestxmin()::text) AS is_oldest,
       COALESCE(a1.sessionid, a2.sessionid)::text AS sessionid,
       COALESCE(a1.pid, a2.pid)::text AS pid,
       COALESCE(a1.usename, a2.usename) AS usename,
       COALESCE(a1.application_name, a2.application_name) AS application_name,
       COALESCE(a1.state, a2.state) AS state,
       EXTRACT(EPOCH FROM (now() - COALESCE(a1.xact_start, a2.xact_start))) AS xact_age_s,
       COALESCE(a1.unique_sql_id, a2.unique_sql_id)::text AS unique_sql_id,
       substr(COALESCE(a1.query, a2.query), 1, 200) AS query,
       (COALESCE(a1.client_port, a2.client_port) IS NULL) AS background
  FROM pg_running_xacts r
  LEFT JOIN pg_stat_activity a1 ON a1.sessionid = r.pid
  LEFT JOIN pg_stat_activity a2 ON a1.sessionid IS NULL AND a2.pid = r.pid
 WHERE r.xmin::text <> ''0''
   AND COALESCE(a1.pid, a2.pid, 0) <> pg_backend_pid()
 ORDER BY r.xmin::text::bigint
 LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [waitevent.events]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'waitevent.events', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH b AS (SELECT snap_type AS wait_class, snap_event AS event, sum(snap_wait) AS waits, sum(snap_total_wait_time) AS wt
             FROM snapshot.snap_global_wait_events WHERE snapshot_id={{b}} GROUP BY snap_type, snap_event),
     e AS (SELECT snap_type AS wait_class, snap_event AS event, sum(snap_wait) AS waits, sum(snap_total_wait_time) AS wt
             FROM snapshot.snap_global_wait_events WHERE snapshot_id={{e}} GROUP BY snap_type, snap_event)
SELECT e.wait_class,
       e.event,
       SUM(e.waits-b.waits) AS waits,
       SUM(e.wt-b.wt)       AS wait_us
FROM e JOIN b USING (wait_class, event)
WHERE upper(e.wait_class) NOT IN (''STATUS'',''NONE'')
GROUP BY e.wait_class, e.event
HAVING SUM(e.wt-b.wt) > 0
ORDER BY wait_us DESC LIMIT {{top}};
', '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false},{"key":"top","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [waitevent.instance_time]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'waitevent.instance_time', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH b AS (SELECT snap_stat_name AS stat_name, sum(snap_value) AS v
             FROM snapshot.snap_global_instance_time
            WHERE snapshot_id = {{b}} GROUP BY snap_stat_name),
     e AS (SELECT snap_stat_name AS stat_name, sum(snap_value) AS v
             FROM snapshot.snap_global_instance_time
            WHERE snapshot_id = {{e}} GROUP BY snap_stat_name)
SELECT e.stat_name AS stat_name,
       (e.v - b.v)  AS delta_us
  FROM e JOIN b USING (stat_name)
 ORDER BY delta_us DESC;
', '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [wdr.cache]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'wdr.cache', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH b AS (SELECT db_name, snap_schemaname, snap_relname,
                  (COALESCE(snap_heap_blks_read,0)+COALESCE(snap_idx_blks_read,0)) AS phys,
                  (COALESCE(snap_heap_blks_hit,0)+COALESCE(snap_idx_blks_hit,0))   AS logi
             FROM snapshot.snap_summary_statio_all_tables WHERE snapshot_id={{b}}),
     e AS (SELECT db_name, snap_schemaname, snap_relname,
                  (COALESCE(snap_heap_blks_read,0)+COALESCE(snap_idx_blks_read,0)) AS phys,
                  (COALESCE(snap_heap_blks_hit,0)+COALESCE(snap_idx_blks_hit,0))   AS logi
             FROM snapshot.snap_summary_statio_all_tables WHERE snapshot_id={{e}})
SELECT e.snap_relname,
       (e.phys - COALESCE(b.phys, 0)) AS phys_read,
       (e.logi - COALESCE(b.logi, 0)) AS logical_read
FROM e LEFT JOIN b USING (db_name, snap_schemaname, snap_relname)
WHERE (e.phys - COALESCE(b.phys, 0)) > 0
ORDER BY phys_read DESC LIMIT {{top}};
', '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false},{"key":"top","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [wdr.checkpoint]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'wdr.checkpoint', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH b AS (SELECT snap_node_name, snap_checkpoints_timed AS timed, snap_checkpoints_req AS req
             FROM snapshot.snap_global_bgwriter_stat WHERE snapshot_id={{b}}),
     e AS (SELECT snap_node_name, snap_checkpoints_timed AS timed, snap_checkpoints_req AS req
             FROM snapshot.snap_global_bgwriter_stat WHERE snapshot_id={{e}})
SELECT COALESCE(SUM(e.timed-b.timed),0) AS checkpoints_timed,
       COALESCE(SUM(e.req-b.req),0)     AS checkpoints_req
FROM e JOIN b USING (snap_node_name);
', '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [wdr.db_stat]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'wdr.db_stat', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH b AS (SELECT snap_datname, snap_xact_commit, snap_xact_rollback, snap_deadlocks,
                  snap_temp_bytes, snap_blks_hit, snap_blks_read
             FROM snapshot.snap_summary_stat_database WHERE snapshot_id={{b}}),
     e AS (SELECT snap_datname, snap_xact_commit, snap_xact_rollback, snap_deadlocks,
                  snap_temp_bytes, snap_blks_hit, snap_blks_read
             FROM snapshot.snap_summary_stat_database WHERE snapshot_id={{e}})
SELECT COALESCE(SUM(e.snap_xact_commit - COALESCE(b.snap_xact_commit, 0)),0)     AS xact_commit,
       COALESCE(SUM(e.snap_xact_rollback - COALESCE(b.snap_xact_rollback, 0)),0) AS xact_rollback,
       COALESCE(SUM(e.snap_deadlocks - COALESCE(b.snap_deadlocks, 0)),0)         AS deadlocks,
       COALESCE(SUM(e.snap_temp_bytes - COALESCE(b.snap_temp_bytes, 0)),0)       AS temp_bytes,
       COALESCE(SUM(e.snap_blks_hit - COALESCE(b.snap_blks_hit, 0)),0)           AS blks_hit,
       COALESCE(SUM(e.snap_blks_read - COALESCE(b.snap_blks_read, 0)),0)         AS blks_read
FROM e LEFT JOIN b USING (snap_datname);
', '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [wdr.db_summary]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'wdr.db_summary', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH b AS (SELECT snap_datname, snap_xact_commit, snap_blks_read, snap_blks_hit
             FROM snapshot.snap_summary_stat_database WHERE snapshot_id={{b}}),
     e AS (SELECT snap_datname, snap_xact_commit, snap_blks_read, snap_blks_hit
             FROM snapshot.snap_summary_stat_database WHERE snapshot_id={{e}})
SELECT COALESCE(SUM(e.snap_xact_commit - COALESCE(b.snap_xact_commit, 0)),0) AS xact_commit,
       COALESCE(SUM(e.snap_blks_read - COALESCE(b.snap_blks_read, 0)),0)     AS blks_read,
       COALESCE(SUM(e.snap_blks_hit - COALESCE(b.snap_blks_hit, 0)),0)       AS blks_hit
FROM e LEFT JOIN b USING (snap_datname);
', '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [wdr.file_io]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'wdr.file_io', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH b AS (SELECT snap_filenum, snap_dbid, snap_spcid, snap_phyrds AS reads, snap_phywrts AS writes
             FROM snapshot.snap_summary_file_iostat WHERE snapshot_id={{b}}),
     e AS (SELECT snap_filenum, snap_dbid, snap_spcid, snap_phyrds AS reads, snap_phywrts AS writes
             FROM snapshot.snap_summary_file_iostat WHERE snapshot_id={{e}})
SELECT (''db''||e.snap_dbid||''/spc''||e.snap_spcid||''/f''||e.snap_filenum) AS filename,
       (e.reads  - COALESCE(b.reads,  0)) AS reads,
       (e.writes - COALESCE(b.writes, 0)) AS writes
FROM e LEFT JOIN b USING (snap_filenum, snap_dbid, snap_spcid)
WHERE (e.reads  - COALESCE(b.reads,  0)) > 0
   OR (e.writes - COALESCE(b.writes, 0)) > 0
ORDER BY reads DESC LIMIT {{top}};
', '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false},{"key":"top","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [wdr.load_profile]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'wdr.load_profile', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH b AS (SELECT snap_unique_sql_id AS sid, sum(snap_total_elapse_time) AS t, sum(snap_cpu_time) AS c
             FROM snapshot.snap_summary_statement WHERE snapshot_id={{b}} GROUP BY snap_unique_sql_id),
     e AS (SELECT snap_unique_sql_id AS sid, sum(snap_total_elapse_time) AS t, sum(snap_cpu_time) AS c
             FROM snapshot.snap_summary_statement WHERE snapshot_id={{e}} GROUP BY snap_unique_sql_id)
SELECT COALESCE(SUM(e.t-b.t),0)  AS db_time_us,
       COALESCE(SUM(e.c-b.c),0)  AS cpu_time_us
FROM e JOIN b USING (sid);
', '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [wdr.native_report]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'wdr.native_report', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT generate_wdr_report({{begin}}, {{end}}, ''all'', ''{{scope}}'', ''{{node}}'') AS report_line;
', '[{"key":"begin","value":"","type":"INTEGER","autoAcquire":false},{"key":"end","value":"","type":"INTEGER","autoAcquire":false},{"key":"scope","value":"","type":"STRING","autoAcquire":false},{"key":"node","value":"","type":"STRING","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [wdr.node_name]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'wdr.node_name', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SHOW pgxc_node_name;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [wdr.plan_in_window]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'wdr.plan_in_window', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT to_char(start_time, ''YYYY-MM-DD HH24:MI:SS'') AS start_time,
       round(db_time / 1000.0, 1) AS db_time_ms,
       n_returned_rows,
       query_plan
  FROM dbe_perf.statement_history
 WHERE unique_query_id = {{sid}}
   AND start_time >= CAST(''{{begin_time}}'' AS TIMESTAMP)
   AND start_time <= CAST(''{{end_time}}'' AS TIMESTAMP)
   AND length(query_plan) > 0
 ORDER BY start_time DESC
 LIMIT 1;
', '[{"key":"sid","value":"","type":"INTEGER","autoAcquire":false},{"key":"begin_time","value":"","type":"DATETIME","autoAcquire":false},{"key":"end_time","value":"","type":"DATETIME","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [wdr.redo_io]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'wdr.redo_io', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT COALESCE(SUM(e.snap_phywrts - b.snap_phywrts), 0) AS writes,
       COALESCE(SUM(e.snap_phyblkwrt - b.snap_phyblkwrt), 0) AS blocks
  FROM snapshot.snap_global_file_redo_iostat e
  JOIN snapshot.snap_global_file_redo_iostat b
    ON b.snapshot_id = {{b}} AND b.snap_node_name = e.snap_node_name
 WHERE e.snapshot_id = {{e}};
', '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [wdr.redo_io_live]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'wdr.redo_io_live', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT COALESCE(SUM(phywrts), 0) AS writes,
       COALESCE(SUM(phyblkwrt), 0) AS blocks
  FROM dbe_perf.file_redo_iostat;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [wdr.snapshots]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'wdr.snapshots', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT snapshot_id,
       to_char(start_ts,''YYYY-MM-DD HH24:MI:SS'') AS start_ts,
       to_char(end_ts,''YYYY-MM-DD HH24:MI:SS'')   AS end_ts,
       round(EXTRACT(EPOCH FROM (end_ts-start_ts))/60)::bigint AS dur_min
FROM snapshot.snapshot ORDER BY snapshot_id DESC LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [wdr.table_writes]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'wdr.table_writes', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT schema, "table", is_toast, ins, upd, del
  FROM (SELECT COALESCE(pn.nspname, e.snap_schemaname) AS schema,
               COALESCE(pc.relname, e.snap_relname) AS "table",
               (e.snap_schemaname = ''pg_toast'') AS is_toast,
               SUM(e.snap_n_tup_ins - COALESCE(b.snap_n_tup_ins, 0)) AS ins,
               SUM(e.snap_n_tup_upd - COALESCE(b.snap_n_tup_upd, 0)) AS upd,
               SUM(e.snap_n_tup_del - COALESCE(b.snap_n_tup_del, 0)) AS del
          FROM snapshot.snap_global_stat_all_tables e
          LEFT JOIN snapshot.snap_global_stat_all_tables b
            ON b.snapshot_id = {{b}} AND b.snap_relid = e.snap_relid
           AND b.db_name = e.db_name AND b.snap_node_name = e.snap_node_name
          LEFT JOIN pg_class pc ON e.snap_schemaname = ''pg_toast'' AND pc.reltoastrelid = e.snap_relid
          LEFT JOIN pg_namespace pn ON pn.oid = pc.relnamespace
         WHERE e.snapshot_id = {{e}}
         GROUP BY 1, 2, 3) t
 WHERE schema NOT IN (''pg_catalog'',''information_schema'',''snapshot'',''dbe_perf'',''dbe_pldeveloper'',''cstore'',''pg_toast'')
   AND ins + upd + del > 0
 ORDER BY ins + upd + del DESC
 LIMIT {{top}};
', '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false},{"key":"top","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [wdr.top_sql]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'wdr.top_sql', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH endpoints AS (
  SELECT snap_unique_sql_id AS sid, snap_node_name, snap_user_name,
         count(CASE WHEN snapshot_id={{b}} THEN 1 END) AS nb,
         count(CASE WHEN snapshot_id={{e}} THEN 1 END) AS ne,
         max(CASE WHEN snapshot_id={{e}} THEN snap_query END) AS query,
         max(CASE WHEN snapshot_id={{e}} THEN snap_total_elapse_time END) AS end_elapsed,
         max(CASE WHEN snapshot_id={{e}} THEN snap_n_calls END) -
           max(CASE WHEN snapshot_id={{b}} THEN snap_n_calls END) AS calls,
         max(CASE WHEN snapshot_id={{e}} THEN snap_total_elapse_time END) -
           max(CASE WHEN snapshot_id={{b}} THEN snap_total_elapse_time END) AS elapsed,
         max(CASE WHEN snapshot_id={{e}} THEN snap_cpu_time END) -
           max(CASE WHEN snapshot_id={{b}} THEN snap_cpu_time END) AS cpu,
         max(CASE WHEN snapshot_id={{e}} THEN snap_sort_spill_size END) -
           max(CASE WHEN snapshot_id={{b}} THEN snap_sort_spill_size END) AS sort_kb,
         max(CASE WHEN snapshot_id={{e}} THEN snap_hash_spill_size END) -
           max(CASE WHEN snapshot_id={{b}} THEN snap_hash_spill_size END) AS hash_kb,
         max(CASE WHEN snapshot_id={{e}} THEN snap_n_blocks_fetched END) -
           max(CASE WHEN snapshot_id={{b}} THEN snap_n_blocks_fetched END) AS fetched,
         max(CASE WHEN snapshot_id={{e}} THEN snap_n_blocks_hit END) -
           max(CASE WHEN snapshot_id={{b}} THEN snap_n_blocks_hit END) AS hit
    FROM snapshot.snap_summary_statement
   WHERE snapshot_id IN ({{b}}, {{e}})
   GROUP BY snap_unique_sql_id, snap_node_name, snap_user_name
), checked AS (
  SELECT *, nb=1 AND ne=1 AND snap_node_name IS NOT NULL AND snap_user_name IS NOT NULL AS paired,
         coalesce(calls<0,false) OR coalesce(elapsed<0,false) OR coalesce(cpu<0,false)
         OR coalesce(sort_kb<0,false) OR coalesce(hash_kb<0,false)
         OR coalesce(fetched<0,false) OR coalesce(hit<0,false) AS decreased
    FROM endpoints
), totals AS (
  SELECT sid, max(query) AS query,
         count(CASE WHEN nb>0 THEN 1 END) AS begin_groups,
         count(CASE WHEN ne>0 THEN 1 END) AS end_groups,
         count(CASE WHEN paired THEN 1 END) AS paired_groups,
         bool_and(paired) AS complete, bool_or(decreased) AS decreased,
         CASE WHEN bool_and(ne=0 OR (ne=1 AND end_elapsed IS NOT NULL)) THEN sum(end_elapsed) END AS end_elapsed_us,
         CASE WHEN bool_and(paired AND NOT decreased AND calls IS NOT NULL) THEN sum(calls) END AS calls,
         CASE WHEN bool_and(paired AND NOT decreased AND elapsed IS NOT NULL) THEN sum(elapsed) END AS elapsed_us,
         CASE WHEN bool_and(paired AND NOT decreased AND cpu IS NOT NULL) THEN sum(cpu) END AS cpu_us,
         CASE WHEN bool_and(paired AND NOT decreased AND sort_kb IS NOT NULL AND hash_kb IS NOT NULL)
              THEN sum(sort_kb + hash_kb) END AS spill_kb,
         CASE WHEN bool_and(paired AND NOT decreased AND coalesce(fetched>=hit,false))
              THEN sum(fetched - hit) END AS phys_blocks
    FROM checked GROUP BY sid
), ranked AS (
  SELECT *, CASE WHEN begin_groups=0 THEN ''end_only'' WHEN NOT complete THEN ''partial_endpoints''
                 WHEN decreased THEN ''counter_decreased'' WHEN elapsed_us IS NULL THEN ''missing_elapsed''
                 ELSE ''measured'' END AS window_status,
         row_number() OVER (PARTITION BY (elapsed_us IS NULL) ORDER BY elapsed_us DESC NULLS LAST, sid) AS position
    FROM totals WHERE end_groups>0 AND (elapsed_us IS NULL OR elapsed_us>0)
)
SELECT sid, query, calls, elapsed_us, cpu_us, spill_kb, phys_blocks, window_status,
       begin_groups, end_groups, paired_groups, end_elapsed_us
  FROM ranked WHERE position<={{top}}
 ORDER BY elapsed_us DESC NULLS LAST, sid;
', '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false},{"key":"top","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [wdr.waits]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'wdr.waits', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH b AS (SELECT snap_type AS wait_class, snap_event AS event, sum(snap_wait) AS waits, sum(snap_total_wait_time) AS wt
             FROM snapshot.snap_global_wait_events WHERE snapshot_id={{b}} GROUP BY snap_type, snap_event),
     e AS (SELECT snap_type AS wait_class, snap_event AS event, sum(snap_wait) AS waits, sum(snap_total_wait_time) AS wt
             FROM snapshot.snap_global_wait_events WHERE snapshot_id={{e}} GROUP BY snap_type, snap_event)
SELECT e.wait_class,
       SUM(e.waits-b.waits) AS waits,
       SUM(e.wt-b.wt)       AS wait_us
FROM e JOIN b USING (wait_class, event)
WHERE upper(e.wait_class) NOT IN (''STATUS'',''NONE'')
GROUP BY e.wait_class
HAVING SUM(e.wt-b.wt) > 0
ORDER BY wait_us DESC LIMIT {{top}};
', '[{"key":"b","value":"","type":"INTEGER","autoAcquire":false},{"key":"e","value":"","type":"INTEGER","autoAcquire":false},{"key":"top","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [wdr.wdr_enabled]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'wdr.wdr_enabled', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SHOW enable_wdr_snapshot;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [wdr.window]
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'wdr.window', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT to_char(b.start_ts,''YYYY-MM-DD HH24:MI'') AS b_start,
       to_char(e.start_ts,''YYYY-MM-DD HH24:MI'') AS e_start,
       round(EXTRACT(EPOCH FROM (e.start_ts-b.start_ts))/60)::bigint AS dur
FROM (SELECT start_ts FROM snapshot.snapshot WHERE snapshot_id={{begin}}) b,
     (SELECT start_ts FROM snapshot.snapshot WHERE snapshot_id={{end}}) e;
', '[{"key":"begin","value":"","type":"INTEGER","autoAcquire":false},{"key":"end","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- =====================================================================
-- 三、导入后自检
-- =====================================================================
-- 只看 SQL 脚本:管控 API 登记(scripts-api.sql,script_type = 'API')也在 scene = 'AGENT' 里,自检都带 script_type = 'SQL'。
-- 本版的脚本应各有且只有一条(应返回 0 行):
--   SELECT script_name, count(*) FROM grmp.script_config WHERE scene = 'AGENT' AND script_type = 'SQL' GROUP BY script_name HAVING count(*) <> 1;
-- 正文应与本版一致(应返回 0 行;库编码为 UTF8 时 md5 与这里一致):
--   SELECT c.script_name FROM grmp.script_config c
--     JOIN (VALUES
--     ('adhoc.activity', 'f6478628b282291a48843a2d49ce8e88'),
--     ('adhoc.asp_window', 'bddafb840e1c35b24ca53625277afcaa'),
--     ('adhoc.bgwriter', 'f5cfcf5a48ab6e1ce3b803cd83f9edbd'),
--     ('adhoc.database', '60059b54f02bf7bcc334be8fbf64a87d'),
--     ('adhoc.db_conflicts', 'a9fb70710d5f021d4339919d8db37c39'),
--     ('adhoc.locks', 'a7f2ae1c632f3b6737a21299c48c2b1f'),
--     ('adhoc.prepared_xacts', 'b04b46915b8cfd0f0b7a232587c15a5a'),
--     ('adhoc.repl_slots', '7a80195ce05db0d18b9b1aee91a44a3e'),
--     ('adhoc.replication', '2f21aa597cefecd33da759e1a17b672e'),
--     ('adhoc.session_memory', '9903dbd9ae8940ed3ca40a8fc6bb1baf'),
--     ('adhoc.settings', 'c234232c7860764c6783cfc60240e649'),
--     ('adhoc.statio_tables', 'f2cf6939514ad93914166ce5507ad004'),
--     ('adhoc.stmt_history_window', '41a1a4d2d6acaae9e06f99991afe9c0b'),
--     ('adhoc.table_sizes', '3f4a1869393032dfe9e205b3765c1b7b'),
--     ('adhoc.thread_wait', 'a36da98e93df3faa392175f5e983782f'),
--     ('adhoc.user_functions', '2118011aa82c07da02cb2263f9d7ca68'),
--     ('adhoc.user_indexes', '13fa89da29cca5ea013c449b29941cd6'),
--     ('adhoc.user_tables', '6067382f32b50411a898c19ef7cf66e6'),
--     ('adhoc.wlm_sessions', 'c975c6867a652860ea7f18fee04d458e'),
--     ('adhoc.xact_tables', 'e1802ca67072bea22bb2538dbc1ad7e0'),
--     ('change.config_diff', 'eec28bd605c02398ab168f65a3d5afd7'),
--     ('change.recent_ddl', 'b9fe09093e4e4a3a0e069b07d0911b8d'),
--     ('change.recent_stats', '6010b461f6c332f3495a88c267cf2703'),
--     ('config.db_role_settings', 'd8116c7f1edbf88d6f9bda59269fcfa8'),
--     ('config.settings', 'a244698242f95449774374f2b2e98eb0'),
--     ('diag.asp_app_series', '1193b614e96819b63e31b65e3b831613'),
--     ('diag.asp_sql_series', '6ce890905ae11d86dc62e228bf06900f'),
--     ('diag.asp_wait_series', 'ec922c718de3db565d2c5ce0ddc5920c'),
--     ('diag.sql_baseline_compare', '051393a6449f5893d20b6c81ef5ed52f'),
--     ('diag.sql_plan_drift', '4c3a4d34c07d7af7a70fd6af59b1e35a'),
--     ('diag.stmt_hist_series', 'c816dbca994b01bb5407036ac2969551'),
--     ('diag.table_impact', '2f6e63a67c6b5eea7ba855b02b47fe6f'),
--     ('diag.wdr_wait_series', '89e33cec2c0db5b48c31c089d9610682'),
--     ('diag.xact_rollback_risk', '2c178eb68f7f83e6e8133d297c3ee5f3'),
--     ('emergency.snapshot_capture', '59cf6d424fa31d05acbc7bceec10fbe0'),
--     ('env.app_connections', '7f6ebb7e8153ebdb691ca6e83510700e'),
--     ('env.fingerprint', '8f6c55e1dd8229a3d8820c5daf0f9940'),
--     ('env.obs_coverage', 'c46a922285542c51ca8087b5c967c19e'),
--     ('env.os_runtime', '944e77272dbdfdc410ea85da6b319756'),
--     ('env.scheduled_jobs', '890828d9aa73c0fe7d8968a153baf074'),
--     ('env.top_tables', 'ccd6316d3cb7eeef20cf5726a556438b'),
--     ('env.version_probe', '77cb5988630982b54ba8d8858b06e0f4'),
--     ('env.wdr_coverage', '5d3a06b00e1e35a8925f60d1385eac70'),
--     ('env.wdr_load_series', 'a8abfa93b1d251f7c7cfece01c90cb45'),
--     ('explain.active_pid', 'd3483e221fa6ae60e7dabdf52bb00a3b'),
--     ('explain.from_history', 'd708b58815392027d90a6ee775c1985a'),
--     ('explain.from_statement', '356782475dd1118b46ddcb1627b3b4dd'),
--     ('explain.kernel_funcs', '46bab9604c9c4d0e4e4845d23bc9a0aa'),
--     ('explain.plan_from_history', 'e5b4d2752f2a85d3d9de6009dce17325'),
--     ('explain.plan_text', 'f8cb32f9e885e362cfc278073ba7f574'),
--     ('explain.plan_text_analyze', 'f8cb32f9e885e362cfc278073ba7f574'),
--     ('explain.relation_schemas', '408ddeb7b91395ff0fa53ad794b47ba1'),
--     ('explain.runtime_plan', '6506e27cc9af92b677ac2c45f890459a'),
--     ('explain.runtime_plan_int4', 'f1dcf24d0082447744ad3117498a4017'),
--     ('explain.session_by_pid', 'f2b87e07779e34854ff086462794b658'),
--     ('health.archive_mode', '1448915837aa44959ed4cd9130467898'),
--     ('health.archive_status', '385aa30189f45b39ec934bd69476612f'),
--     ('health.bgwriter', '52130cb6642f329db7c29373cf69573b'),
--     ('health.conn_concentration', '07030bd38aa881cc62fabe97048cf2ce'),
--     ('health.conn_states', 'b843857b8e76773764b5dd4ed2dd9664'),
--     ('health.db_concurrency', '6de1f1fd49282480e1c80468602133c9'),
--     ('health.hist_long_xact', '0ab19d3f17ae6ee211c489ee3e6e06b6'),
--     ('health.invalid_index', '9020e8dbcccec2962e57762cb1f27455'),
--     ('health.live_counters', '207db942f5ae8a5bc0228d1e2b8cc4ed'),
--     ('health.live_waits', '3f88e98d1aafdf39e52d793c2da0bda5'),
--     ('health.long_xact', '70fe0100346efef8bcb44d22c3763cbb'),
--     ('health.overview', 'a7a54d7c41074216f82238a15facb14c'),
--     ('health.partitions', 'f6e1b8ce279a7fe5d464dd24290457da'),
--     ('health.prepared_xacts', '741b7ca74d6ee5912b0b5dca396fdd1a'),
--     ('health.replication', '5f58857232c13a393b87407eb1f20772'),
--     ('health.slow_sql', 'b7c7ee40a90f0d52bffc2be7bad3b185'),
--     ('health.snap_counters', '0bcad20e9ba51e794592d67e62d89600'),
--     ('health.snap_waits', 'ba1d5a9893ad73ac5e174952b5a9314e'),
--     ('health.stale_stats', 'fe3902c3a95cffa30811cd967bc753eb'),
--     ('health.standby_replay', '2853a9a4e104b41a763878cf2c67c89e'),
--     ('health.stats_window', '6acd77bb9f7ed874751618f0f6682b8d'),
--     ('health.storage', '15f066d47238c5a1453e7d04958715ce'),
--     ('health.sync_commit', 'c20f25b4584600fb9240efd34a7b80fe'),
--     ('health.table_writes', '15f23c63dcdb1cb0e4d080bb35999ab7'),
--     ('health.thread_pool', '0a16251e16bb226019434210d4e4671b'),
--     ('health.unused_index', '3462a0a36063251844d0239adc5be44e'),
--     ('health.wal_slots', 'a6d449a594e5e94ad25a34048b3b7c00'),
--     ('health.write_sessions', '5847611e55f7600bb5989d4a0fed33f2'),
--     ('health.write_sql', '12d155e36a227f9398ab1e615533e8a9'),
--     ('health.xlog_by_session', '2d984b2c3a694e5f578e9ddad769c948'),
--     ('health.xlog_position', '565c39e38ec6fc3ce25642cf5eefe29d'),
--     ('lockwait.chain', 'bd40df3008e150d8935d6a5cc1b85651'),
--     ('lockwait.hist_pairs', 'c6f7f43c3d2773f5643989df0e1f6ed3'),
--     ('lockwait.hist_sessions', '2c3c9463ec50157011786a85f0569fa0'),
--     ('lockwait.hist_status', '12b0cbe9c2ed4f619807a67352b56e0e'),
--     ('lockwait.pairs', '52cfd536e1f5b7564039cb04bbf9c41f'),
--     ('lockwait.root_clues', '106afd265fe182203c3f28f02cc0bd34'),
--     ('login.account_privs', '335ed082558b765886863f81b92c4754'),
--     ('login.current_db', '365d9bd8f934527ff3a53503d9052fd4'),
--     ('memanalyze.activity', '95de2c8d003fe51f8b6a04c53bb4b675'),
--     ('memanalyze.cols_bare', 'c9d84c8f6072b99fdd806b6ca49516da'),
--     ('memanalyze.cols_qualified', 'f2ebbad7d8c1a2a6998b62c9be7cfe8c'),
--     ('memanalyze.context', '5c18b61b847b44188b1380776155f9f9'),
--     ('memanalyze.gucs', 'ca07802b1c013a92d8b28071509db1e0'),
--     ('memanalyze.instance', '7147b797a40823539783d691c73ab447'),
--     ('memanalyze.session', '66af934fe9dc5cedc23e93422d020360'),
--     ('memanalyze.session_ctx_top', '05a7c0666719d454d633dcf35b2712ca'),
--     ('memanalyze.sql_mem_history', 'f9a0256bddb29659ab32ccbe329f9701'),
--     ('memanalyze.sql_sort_hash', '5d46ecb1903a5176927ecd5888769cf4'),
--     ('memanalyze.wlm_operator', 'f61d4a124b7e2e1283cbba2ba7da140e'),
--     ('memanalyze.wlm_operator_hist', '0d3136ac3b543ffa8c1aaca247d2d9bf'),
--     ('memanalyze.wlm_sql', 'ef97eb8eee1e7b0383876531d1762dcc'),
--     ('memanalyze.wlm_sql_hist', 'f30541ae878a47982dcfdb4e7be885df'),
--     ('procinfo.key_gucs', '31a9664b328a2fb95209772f99273c90'),
--     ('procinfo.locate_context', '5f755df450f813223ae768ffb0cd94e6'),
--     ('procinfo.locate_schema', 'bafffcec3535f22f739c887e69f79d11'),
--     ('procinfo.locate_search', 'cd2f6244e75792b318feeaae834bc7bc'),
--     ('procinfo.proc_def', '29a5bc2f5578ca1c12058e204b685c43'),
--     ('procinfo.source_adm', '450739529535f131e466282d0bb9eb16'),
--     ('proctune.column_stats', '172aa48c7e995b4af9c7836c55dfabd3'),
--     ('proctune.db_version', 'cfe354dd3d7b7f986472e4692b747bfe'),
--     ('proctune.indexes', '456b672c7a0fa35bcc52939416eece4c'),
--     ('proctune.key_gucs', '31a9664b328a2fb95209772f99273c90'),
--     ('proctune.locate_context', '5f755df450f813223ae768ffb0cd94e6'),
--     ('proctune.locate_schema', 'bafffcec3535f22f739c887e69f79d11'),
--     ('proctune.locate_search', 'cd2f6244e75792b318feeaae834bc7bc'),
--     ('proctune.plan_text', 'f8cb32f9e885e362cfc278073ba7f574'),
--     ('proctune.plan_text_analyze', 'f8cb32f9e885e362cfc278073ba7f574'),
--     ('proctune.proc_def', '29a5bc2f5578ca1c12058e204b685c43'),
--     ('proctune.source_adm', '450739529535f131e466282d0bb9eb16'),
--     ('proctune.sql_from_history', 'd708b58815392027d90a6ee775c1985a'),
--     ('proctune.sql_from_statement', '356782475dd1118b46ddcb1627b3b4dd'),
--     ('proctune.tables', '8ae7339cf964d40aa572e26b721118c8'),
--     ('slowsql.slow_sql', '405627bea9f1631464701ca44c51615f'),
--     ('sqlfetch.from_history', 'd708b58815392027d90a6ee775c1985a'),
--     ('sqlfetch.from_statement', '356782475dd1118b46ddcb1627b3b4dd'),
--     ('sqlreview.from_history', 'd708b58815392027d90a6ee775c1985a'),
--     ('sqlreview.from_statement', '356782475dd1118b46ddcb1627b3b4dd'),
--     ('sqlreview.indexes', '19a4ba21ab26f485afc8df6a0f4392cf'),
--     ('sqlreview.tables', '521948c1c2b6b573968a4a165103e28a'),
--     ('sqlreview.top_sql', 'd46f14d785032fae789380a5459aa1ed'),
--     ('sqltune.column_stats', '172aa48c7e995b4af9c7836c55dfabd3'),
--     ('sqltune.column_types', '043f909ba46a8d79fa8e30aabe4c8b87'),
--     ('sqltune.exec_history', '5b5d626e67999bbd5148c5b19bb757e3'),
--     ('sqltune.from_history', 'd708b58815392027d90a6ee775c1985a'),
--     ('sqltune.from_statement', '356782475dd1118b46ddcb1627b3b4dd'),
--     ('sqltune.indexes', '71b10a0062fe0099d4de1be19cebc97d'),
--     ('sqltune.key_gucs', '31a9664b328a2fb95209772f99273c90'),
--     ('sqltune.plan_json', 'aba223844aafe19d400b698deaa5d84d'),
--     ('sqltune.plan_text', 'f8cb32f9e885e362cfc278073ba7f574'),
--     ('sqltune.plan_text_analyze', 'f8cb32f9e885e362cfc278073ba7f574'),
--     ('sqltune.plan_yaml', 'cc9b79df3c8b927ff8730b27cdaca9a1'),
--     ('sqltune.stat_now', 'f4205bdd2e7c10849b0df09291b312c1'),
--     ('sqltune.stat_trend', 'f93c0bf5c64c6fcd2bbb63d0221aac66'),
--     ('sqltune.stats_freshness', 'b1b4b60b863280fe4dd11d02a6f81b9d'),
--     ('sqltune.tables', '8ae7339cf964d40aa572e26b721118c8'),
--     ('sqltune.version', 'cfe354dd3d7b7f986472e4692b747bfe'),
--     ('topproc.top_procs', 'c9b7b75f9dff3848494428089d5cadc7'),
--     ('topsql.snap_statement', '0c4a42e820dc0879e61821adafbf7f00'),
--     ('topsql.top_sql', 'f9bed18dc83c87edc02c3e01dd2c342d'),
--     ('vacuum.autovac_settings', '9f2834eebf3d7ba903a8d2a631c58e42'),
--     ('vacuum.autovac_workers', 'd247b337abc1c850eab0dfe8a958a200'),
--     ('vacuum.bloat_estimate', '7c57869002f7b31779614b55bfdf3659'),
--     ('vacuum.dead_tuples', 'eef6217b4dfc89438182caf0bf2d2d4d'),
--     ('vacuum.freeze_age', 'c67d1b45a71f34abf6fa988e9d4c3ca3'),
--     ('vacuum.kernel_info', '8d7ba285df74407b1c82bda724bbe545'),
--     ('vacuum.oldest_xmin', 'c3e79a3206f4159c0a4e2460b1126555'),
--     ('vacuum.table_freeze_age', '8b1e2ea4f81c67270e4c2e78dfe099d9'),
--     ('vacuum.xid_lag', 'f1e63de79e4d157628b798840642a7c8'),
--     ('vacuum.xmin_holder', '4c1d617d2bbdf35592c1181bfc1e16d0'),
--     ('waitevent.events', '72dd420e97b07806275ddb6b67fa0a8d'),
--     ('waitevent.instance_time', '002d0718a4ecbfd87922ba393779b146'),
--     ('wdr.cache', '9d35cedf61c2f55a4563f7395ba53037'),
--     ('wdr.checkpoint', '99dabd0f4c8b2f883fb9b45317b09c6b'),
--     ('wdr.db_stat', 'bdf3667ce5cdc0b8d34a321066588323'),
--     ('wdr.db_summary', 'ad7ea4caf8b9d3b09f35f4993180f22d'),
--     ('wdr.file_io', 'b920c027db1d422948fb7f44f57c3dcc'),
--     ('wdr.load_profile', '78103887c59fefd89020d922ccda5584'),
--     ('wdr.native_report', '0f250703f94ff7c20fa3a7090bb919d7'),
--     ('wdr.node_name', '2e35db109b08a56e2b194bfc26e23ea2'),
--     ('wdr.plan_in_window', 'e5539435565d7c42d474f267d1e32968'),
--     ('wdr.redo_io', 'ea421e637cdad601389b91847b040474'),
--     ('wdr.redo_io_live', '01278f5f96e17d92d499d37d22735c4f'),
--     ('wdr.snapshots', 'b59b887b3950a5a0c9619c1804efea87'),
--     ('wdr.table_writes', 'edf2960a5e3d5ea05622656cf77e206f'),
--     ('wdr.top_sql', '269a46120deba30bbfe59123fc80c9c8'),
--     ('wdr.waits', '85f99b49073ac92a1019b91bdb1a0fb8'),
--     ('wdr.wdr_enabled', 'e41b2c4c89fea3d979cd86cc43c726d4'),
--     ('wdr.window', 'd234cc04f201411256e1ca1b857ac888')) AS v(name, sum) ON c.script_name = v.name
--    WHERE md5(c.script_content) <> v.sum;
-- 执行库应与本版一致(appbusiness 应为 51 条,且都以 dbName 开头):
--   SELECT count(*) FROM grmp.script_config WHERE scene = 'AGENT' AND script_type = 'SQL' AND database_type = 'appbusiness';
--   SELECT script_name FROM grmp.script_config WHERE scene = 'AGENT' AND script_type = 'SQL' AND database_type = 'appbusiness'
--      AND parameter_config NOT LIKE '[{"key":"dbName",%';     -- 应返回 0 行
-- 最后用智能体跑一次部署自检(gaussdb-login 的 selfcheck.py),白名单一项应为 ✓。
