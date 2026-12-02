-- =====================================================================
-- GRMP 诊断脚本白名单 · 对齐到本版(与同目录 scripts.sql 同一版,共 135 条)
-- =====================================================================
--
-- 不管现在导到了哪一份增量,按下面做完就与本版一致,不用再按顺序导各份增量:
--   一、按脚本名更新(135 条 UPDATE)—— 整段执行。已登记的覆盖成本版的正文、执行库与参数定义;
--       还没登记的那几条更新 0 行,无害。
--   二、补登记(135 条 INSERT,每条前面标了脚本名)—— **只执行部署自检报「缺」的那几条**,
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
-- 一、按脚本名更新 135 条(整段执行)
-- =====================================================================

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
   SET script_content   = 'SELECT schema_name,
       to_char(start_time, ''YYYY-MM-DD HH24:MI:SS'') AS start_time,
       round(db_time / 1000.0, 1) AS db_time_ms,
       n_returned_rows,
       query_plan
  FROM dbe_perf.statement_history
 WHERE unique_query_id = {{sid}}
   AND query_plan IS NOT NULL AND query_plan <> ''''
 ORDER BY start_time DESC
 LIMIT 1;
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
   SET script_content   = 'SELECT application_name,
       COALESCE(client_addr::text,'''') AS client_addr,
       state, sync_state,
       pg_xlog_location_diff(sender_sent_location, receiver_replay_location)::bigint AS lag_bytes
FROM pg_stat_replication;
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
  ROUND(sum(snap_data_io_time)/1000000::numeric, 2) AS io_sec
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
  user_name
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
             CASE WHEN count(DISTINCT user_name) = 1 THEN max(user_name) END AS user_name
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
   AND query_plan IS NOT NULL AND query_plan <> ''''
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
   SET script_content   = 'WITH b AS (SELECT snap_unique_sql_id AS sid, max(snap_query) AS query,
                  sum(snap_n_calls) AS calls, sum(snap_total_elapse_time) AS elapsed, sum(snap_cpu_time) AS cpu,
                  sum(COALESCE(snap_sort_spill_size,0)+COALESCE(snap_hash_spill_size,0)) AS spill,
                  sum(snap_n_blocks_fetched-snap_n_blocks_hit) AS phys
             FROM snapshot.snap_summary_statement WHERE snapshot_id={{b}} GROUP BY snap_unique_sql_id),
     e AS (SELECT snap_unique_sql_id AS sid, max(snap_query) AS query,
                  sum(snap_n_calls) AS calls, sum(snap_total_elapse_time) AS elapsed, sum(snap_cpu_time) AS cpu,
                  sum(COALESCE(snap_sort_spill_size,0)+COALESCE(snap_hash_spill_size,0)) AS spill,
                  sum(snap_n_blocks_fetched-snap_n_blocks_hit) AS phys
             FROM snapshot.snap_summary_statement WHERE snapshot_id={{e}} GROUP BY snap_unique_sql_id)
SELECT e.sid, e.query,
       (e.calls   - COALESCE(b.calls,   0)) AS calls,
       (e.elapsed - COALESCE(b.elapsed, 0)) AS elapsed_us,
       (e.cpu     - COALESCE(b.cpu,     0)) AS cpu_us,
       (e.spill   - COALESCE(b.spill,   0)) AS spill_kb,
       (e.phys    - COALESCE(b.phys,    0)) AS phys_blocks
FROM e LEFT JOIN b USING (sid)
WHERE (e.elapsed - COALESCE(b.elapsed, 0)) > 0
ORDER BY elapsed_us DESC LIMIT {{top}};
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
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'explain.plan_from_history', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT schema_name,
       to_char(start_time, ''YYYY-MM-DD HH24:MI:SS'') AS start_time,
       round(db_time / 1000.0, 1) AS db_time_ms,
       n_returned_rows,
       query_plan
  FROM dbe_perf.statement_history
 WHERE unique_query_id = {{sid}}
   AND query_plan IS NOT NULL AND query_plan <> ''''
 ORDER BY start_time DESC
 LIMIT 1;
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
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'health.replication', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT application_name,
       COALESCE(client_addr::text,'''') AS client_addr,
       state, sync_state,
       pg_xlog_location_diff(sender_sent_location, receiver_replay_location)::bigint AS lag_bytes
FROM pg_stat_replication;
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
  ROUND(sum(snap_data_io_time)/1000000::numeric, 2) AS io_sec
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
  user_name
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
             CASE WHEN count(DISTINCT user_name) = 1 THEN max(user_name) END AS user_name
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
   AND query_plan IS NOT NULL AND query_plan <> ''''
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
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'wdr.top_sql', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'WITH b AS (SELECT snap_unique_sql_id AS sid, max(snap_query) AS query,
                  sum(snap_n_calls) AS calls, sum(snap_total_elapse_time) AS elapsed, sum(snap_cpu_time) AS cpu,
                  sum(COALESCE(snap_sort_spill_size,0)+COALESCE(snap_hash_spill_size,0)) AS spill,
                  sum(snap_n_blocks_fetched-snap_n_blocks_hit) AS phys
             FROM snapshot.snap_summary_statement WHERE snapshot_id={{b}} GROUP BY snap_unique_sql_id),
     e AS (SELECT snap_unique_sql_id AS sid, max(snap_query) AS query,
                  sum(snap_n_calls) AS calls, sum(snap_total_elapse_time) AS elapsed, sum(snap_cpu_time) AS cpu,
                  sum(COALESCE(snap_sort_spill_size,0)+COALESCE(snap_hash_spill_size,0)) AS spill,
                  sum(snap_n_blocks_fetched-snap_n_blocks_hit) AS phys
             FROM snapshot.snap_summary_statement WHERE snapshot_id={{e}} GROUP BY snap_unique_sql_id)
SELECT e.sid, e.query,
       (e.calls   - COALESCE(b.calls,   0)) AS calls,
       (e.elapsed - COALESCE(b.elapsed, 0)) AS elapsed_us,
       (e.cpu     - COALESCE(b.cpu,     0)) AS cpu_us,
       (e.spill   - COALESCE(b.spill,   0)) AS spill_kb,
       (e.phys    - COALESCE(b.phys,    0)) AS phys_blocks
FROM e LEFT JOIN b USING (sid)
WHERE (e.elapsed - COALESCE(b.elapsed, 0)) > 0
ORDER BY elapsed_us DESC LIMIT {{top}};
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
-- 本版的脚本应各有且只有一条(应返回 0 行):
--   SELECT script_name, count(*) FROM grmp.script_config WHERE scene = 'AGENT' GROUP BY script_name HAVING count(*) <> 1;
-- 正文应与本版一致(应返回 0 行;库编码为 UTF8 时 md5 与这里一致):
--   SELECT c.script_name FROM grmp.script_config c
--     JOIN (VALUES
--     ('config.settings', 'a244698242f95449774374f2b2e98eb0'),
--     ('explain.active_pid', 'd3483e221fa6ae60e7dabdf52bb00a3b'),
--     ('explain.from_history', 'd708b58815392027d90a6ee775c1985a'),
--     ('explain.from_statement', '356782475dd1118b46ddcb1627b3b4dd'),
--     ('explain.kernel_funcs', '46bab9604c9c4d0e4e4845d23bc9a0aa'),
--     ('explain.plan_from_history', '827427c4ac95d64d8388ddc2c0c05c9b'),
--     ('explain.plan_text', 'f8cb32f9e885e362cfc278073ba7f574'),
--     ('explain.plan_text_analyze', 'f8cb32f9e885e362cfc278073ba7f574'),
--     ('explain.relation_schemas', '408ddeb7b91395ff0fa53ad794b47ba1'),
--     ('explain.runtime_plan', '6506e27cc9af92b677ac2c45f890459a'),
--     ('explain.runtime_plan_int4', 'f1dcf24d0082447744ad3117498a4017'),
--     ('explain.session_by_pid', 'f2b87e07779e34854ff086462794b658'),
--     ('health.archive_mode', '1448915837aa44959ed4cd9130467898'),
--     ('health.bgwriter', '52130cb6642f329db7c29373cf69573b'),
--     ('health.conn_concentration', '07030bd38aa881cc62fabe97048cf2ce'),
--     ('health.conn_states', 'b843857b8e76773764b5dd4ed2dd9664'),
--     ('health.db_concurrency', '6de1f1fd49282480e1c80468602133c9'),
--     ('health.invalid_index', '9020e8dbcccec2962e57762cb1f27455'),
--     ('health.live_counters', '207db942f5ae8a5bc0228d1e2b8cc4ed'),
--     ('health.live_waits', '3f88e98d1aafdf39e52d793c2da0bda5'),
--     ('health.long_xact', '70fe0100346efef8bcb44d22c3763cbb'),
--     ('health.overview', 'a7a54d7c41074216f82238a15facb14c'),
--     ('health.partitions', 'f6e1b8ce279a7fe5d464dd24290457da'),
--     ('health.prepared_xacts', '741b7ca74d6ee5912b0b5dca396fdd1a'),
--     ('health.replication', 'b46489e9338807782363eb805fa5b052'),
--     ('health.slow_sql', 'b7c7ee40a90f0d52bffc2be7bad3b185'),
--     ('health.snap_counters', '0bcad20e9ba51e794592d67e62d89600'),
--     ('health.snap_waits', 'ba1d5a9893ad73ac5e174952b5a9314e'),
--     ('health.stale_stats', 'fe3902c3a95cffa30811cd967bc753eb'),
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
--     ('topsql.snap_statement', '27e91352ea9c8babd2f92ec07cf5ec77'),
--     ('topsql.top_sql', '1d6881b03063b748466dcba08a3b1837'),
--     ('vacuum.autovac_settings', '9f2834eebf3d7ba903a8d2a631c58e42'),
--     ('vacuum.autovac_workers', 'd247b337abc1c850eab0dfe8a958a200'),
--     ('vacuum.bloat_estimate', '7c57869002f7b31779614b55bfdf3659'),
--     ('vacuum.dead_tuples', 'eef6217b4dfc89438182caf0bf2d2d4d'),
--     ('vacuum.freeze_age', 'c67d1b45a71f34abf6fa988e9d4c3ca3'),
--     ('vacuum.kernel_info', '8d7ba285df74407b1c82bda724bbe545'),
--     ('vacuum.oldest_xmin', 'c3e79a3206f4159c0a4e2460b1126555'),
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
--     ('wdr.plan_in_window', 'e96fa6a97bf885f4bb869778c8da2bdb'),
--     ('wdr.redo_io', 'ea421e637cdad601389b91847b040474'),
--     ('wdr.redo_io_live', '01278f5f96e17d92d499d37d22735c4f'),
--     ('wdr.snapshots', 'b59b887b3950a5a0c9619c1804efea87'),
--     ('wdr.table_writes', 'edf2960a5e3d5ea05622656cf77e206f'),
--     ('wdr.top_sql', '2c251fa91616f98813ff44a14d96ef23'),
--     ('wdr.waits', '85f99b49073ac92a1019b91bdb1a0fb8'),
--     ('wdr.wdr_enabled', 'e41b2c4c89fea3d979cd86cc43c726d4'),
--     ('wdr.window', 'd234cc04f201411256e1ca1b857ac888')) AS v(name, sum) ON c.script_name = v.name
--    WHERE md5(c.script_content) <> v.sum;
-- 执行库应与本版一致(appbusiness 应为 40 条,且都以 dbName 开头):
--   SELECT count(*) FROM grmp.script_config WHERE scene = 'AGENT' AND database_type = 'appbusiness';
--   SELECT script_name FROM grmp.script_config WHERE scene = 'AGENT' AND database_type = 'appbusiness'
--      AND parameter_config NOT LIKE '[{"key":"dbName",%';     -- 应返回 0 行
-- 最后用智能体跑一次部署自检(gaussdb-login 的 selfcheck.py),白名单一项应为 ✓。
