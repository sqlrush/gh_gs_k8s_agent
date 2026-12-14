-- =====================================================================
-- GRMP 诊断脚本白名单 · 增量导入（2026-12-04）
-- =====================================================================
--
-- 适用前提：已导入过上一版的 135 条脚本。本文件只含相对那一版的**增量**，
-- 不要整份重导（整份见同目录 scripts.sql，共 155 条）。
--
--   新增   20 条 INSERT
--   更新   5 条 UPDATE
--
-- 全部脚本均为**只读查询**，只访问系统视图与系统表，不读业务数据、
-- 不含 DML/DDL、不修改任何对象。
--
-- 执行库（database_type）：appbusiness 的脚本 parameter_config 最前面带
--   {"key":"dbName","value":"","type":"String","autoAcquire":false}，
-- 中间件按调用时传入的 dbName 切到该业务库执行；postgres 的脚本不带 dbName，在 postgres 库执行。
-- 本文件里的 INSERT 带完整的执行库(database_type)与参数定义(parameter_config)。
-- 本文件里的 UPDATE 只改脚本正文(script_content),不动执行库(database_type)与参数定义(parameter_config)。
--
-- 导入前请确认两处与现有规范的对齐：
--   1. `create_user` / `last_modify_user` 当前填 '999999999'，与上一版保持一致；
--      若要求填真实工号，请统一替换。
--   2. id 用 `grmp.script_config_seq.nextval`，不硬编码，避免与现有记录冲突。
--
-- =====================================================================
-- 一、新增 20 条
-- =====================================================================

-- [change.config_diff] 对比两个 WDR 快照之间发生变动的 GUC 参数差异
--   读取：snapshot.snap_global_config_settings（snap_name、snap_setting、snap_unit、snap_context）
--   用途：变更追溯阶段自动找出两快照间被修改过的数据库参数及前后取值。必须在 postgres 库执行。只读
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

-- [change.recent_ddl] 近 N 小时内新建或修改的业务数据库对象（DDL 变更追溯）
--   读取：pg_catalog.pg_object（object_type、ctime、mtime、creator）、pg_class、pg_namespace、pg_proc、gs_package、pg_depend、pg_roles、pg_index（indisprimary）
--   用途：变更追溯阶段排查近期是否发生建表、改表、加删索引或过程变更，按索引 OID 核实主键属性，目录未返回该属性时保留未知，过滤系统与 TOAST 模式。切到业务库执行（appbusiness，带 dbName），兼容 A 与 M/B 模式。只读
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

-- [change.recent_stats] 近 N 小时内执行过 ANALYZE 或 VACUUM 的业务表清单
--   读取：pg_stat_user_tables（schemaname、relname、n_live_tup、n_dead_tup、last_analyze、last_autoanalyze、last_vacuum、last_autovacuum）
--   用途：变更追溯阶段识别近期刚做过统计信息收集或清理的业务表，辅助排查执行计划突变。切到业务库执行（appbusiness，带 dbName），兼容 A 与 M/B 模式。只读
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

-- [diag.sql_baseline_compare] 对比当前故障快照窗与基线快照窗的 Top SQL 增量与新上榜识别
--   读取：snapshot.snap_summary_statement（snap_unique_sql_id、snap_node_name、snap_user_name、snap_n_calls、snap_db_time、snap_cpu_time、snap_data_io_time、snap_query）
--   用途：按 SQL、用户及节点核对两窗端点，比较完整计数。故障窗可测但基线缺样时单列故障窗实测量。必须在 postgres 库执行。只读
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

-- [diag.sql_plan_drift] 检测时段内出现多执行计划或单次耗时突变的 SQL
--   读取：dbe_perf.statement_history（unique_query_id、query_plan 哈希、db_time、cpu_time、lock_wait_time、start_time、query 前 120 字）
--   用途：在性能突变或慢查询排查时自动筛出同一归一化 SQL 出现多份执行计划或单次耗时放大 5 倍以上的候选语句。必须在 postgres 库执行。只读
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

-- [diag.table_impact] 指定业务表的体积、读写扫描画像、表级 reloptions、索引数与外键依赖
--   读取：pg_class、pg_namespace、pg_stat_user_tables、pg_index、pg_constraint
--   用途：确证检查与变更风险量化：区分小热表死元组噪音与真实膨胀，并核清表上索引数与入/出外键依赖。切到业务库执行（appbusiness，带 dbName），兼容 A 与 M/B 模式。只读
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

-- [diag.wdr_wait_series] 按 WDR 快照序列拉取主要等待类别耗时与次数走势
--   读取：snapshot.snapshot、snapshot.snap_global_wait_events（LOCK_EVENT、LWLOCK_EVENT、IO_EVENT、STATUS）
--   用途：还原时段内各类等待事件的耗时拐点，定位问题是从哪一刻起由哪类等待主导。必须在 postgres 库执行。只读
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

-- [diag.xact_rollback_risk] 评估终止指定会话的事务时长、持锁量、受阻塞会话数与内存占用
--   读取：pg_stat_activity、pg_locks、pg_thread_wait_status、dbe_perf.session_memory
--   用途：给出终止异常会话建议前，先量化该事务持续时长、写锁数量、直接被挡会话数与内存占用，辅助评估回滚代价。在 postgres 库执行。只读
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

-- [emergency.snapshot_capture] 应急留证：一次抓取当前非空闲或等锁会话、等待事件、阻塞者与语句摘要
--   读取：pg_stat_activity、pg_thread_wait_status
--   用途：应急处置前一次轻量查询快速保全现场活跃/等锁会话、阻塞关系与 SQL 摘要，避免先止血后现场证据丢失。在 postgres 库执行。只读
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

-- [env.app_connections] 按库、账号、应用名、客户端地址与状态汇总当前连接分布
--   读取：pg_stat_activity（datname、usename、application_name、client_addr、state、xact_start）
--   用途：识别接入应用来源、连接集中度与最长事务持续时长，支撑环境档案与异常连接定位。在 postgres 库执行。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'env.app_connections', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT COALESCE(datname::text, '''') AS datname,
       COALESCE(usename::text, '''') AS usename,
       COALESCE(application_name::text, '''') AS app_name,
       COALESCE(host(client_addr), ''local'') AS client_ip,
       COALESCE(state::text, ''unknown'') AS state,
       count(*)::bigint AS conn_cnt,
       COALESCE(max(EXTRACT(EPOCH FROM (clock_timestamp() - xact_start)))::bigint, 0) AS max_xact_sec
  FROM pg_stat_activity
 WHERE pid <> pg_backend_pid()
 GROUP BY 1, 2, 3, 4, 5
 ORDER BY conn_cnt DESC
 LIMIT {{limit}};
', '[{"key":"limit","value":"","type":"INTEGER","autoAcquire":false}]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [env.fingerprint] 实例轻量指纹（版本、启动时间、主备态、非默认参数及表级 reloptions MD5、统计重置时间）
--   读取：pg_settings（非默认参数计数与聚合 MD5）、pg_db_role_setting、pg_class 与 pg_namespace（非系统表 reloptions）、pg_stat_database（stats_reset）、version()、pg_postmaster_start_time()、pg_is_in_recovery()
--   用途：后续登录快速比对已缓存的环境档案是否失效：检查版本、启动时间、参数与 postgres 库内表选项。业务库可见大表的表选项另由 env.top_tables 验证。指纹在 postgres 库执行。只读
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

-- [env.obs_coverage] 观测数据源覆盖度（statement_history、gs_asp 时间跨度及各库统计重置时间）
--   读取：dbe_perf.statement_history（行数与起止时间）、pg_catalog.gs_asp（落表样本行数与起止时间）、pg_stat_database（stats_reset 与连接数）
--   用途：诊断前量化语句历史、活跃会话落表与库级统计的时间覆盖范围，用于标明证据可信度与盲区。必须在 postgres 库执行。只读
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

-- [env.os_runtime] 操作系统层运行状态指标（CPU、负载、IOWAIT、物理内存等）
--   读取：dbe_perf.os_runtime（name、value）
--   用途：补充操作系统层面的 CPU、负载与物理内存状态，供环境深挖、健康检查与内存分析共用。在 postgres 库执行。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'env.os_runtime', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT name::text AS name, value
  FROM dbe_perf.os_runtime
 ORDER BY name;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [env.scheduled_jobs] 库内 pg_job 定时作业、调度周期、启停状态与失败计数
--   读取：pg_catalog.pg_job（job_id、job_name、dbname、log_user、job_status、enable、interval、last_start_date、last_end_date、next_run_date、failure_count）
--   用途：排查周期性负载尖峰或批处理任务冲突时，掌握库内定时作业的调度窗口与异常失败记录。在 postgres 库执行。只读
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

-- [env.top_tables] 业务库 Top N 大表规模、死活元组、扫描量、索引数与表级 reloptions
--   读取：pg_class（reltuples、relpages、reloptions）、pg_partition、pg_namespace、pg_stat_user_tables（死活元组、扫描量、最近清理与分析时间）、pg_index
--   用途：按普通表与分区表候选集量取大小，并核对可见大表的表级 autovacuum 设置。切到业务库执行（appbusiness，带 dbName），兼容 A 与 M/B 模式。只读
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

-- [env.version_probe] 实例版本、启动时间、主备状态与关键系统视图/列/函数可用矩阵探测
--   读取：pg_class、pg_namespace、pg_attribute、pg_proc 元数据目录，以及 version()、pg_postmaster_start_time()、pg_is_in_recovery()
--   用途：一次调用摸清当前实例的内核版本及关键视图、列与函数可用矩阵，按实测结果动态决定后续取数策略，避免跨版本报错。不访问被探测的目标视图本身。必须在 postgres 库执行。只读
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

-- [env.wdr_coverage] WDR 快照保留起止范围与近 24 小时 / 7 天快照数量
--   读取：snapshot.snapshot（snapshot_id、start_ts、end_ts）
--   用途：单独检查 WDR 快照跨度与密度，未开启 WDR 时可独立降级，不拖垮其它观测项检查。必须在 postgres 库执行。只读
INSERT INTO grmp.script_config (id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid) VALUES (grmp.script_config_seq.nextval, 'SQL', 'env.wdr_coverage', 'postgres', 1, 'ALL', NULL, NULL, NULL, 'centralization', 'SELECT count(*)::bigint AS total_snaps,
       COALESCE(min(snapshot_id), 0)::bigint AS min_snap_id,
       COALESCE(max(snapshot_id), 0)::bigint AS max_snap_id,
       COALESCE(to_char(min(start_ts), ''YYYY-MM-DD HH24:MI:SS''), '''') AS earliest_ts,
       COALESCE(to_char(max(end_ts), ''YYYY-MM-DD HH24:MI:SS''), '''') AS latest_ts,
       COALESCE(sum(CASE WHEN start_ts >= clock_timestamp() - interval ''24 hours'' THEN 1 ELSE 0 END), 0)::bigint AS snaps_24h,
       COALESCE(sum(CASE WHEN start_ts >= clock_timestamp() - interval ''7 days'' THEN 1 ELSE 0 END), 0)::bigint AS snaps_7d
  FROM snapshot.snapshot;
', '[]', 'AGENT', 1, '999999999', now(), '999999999', NULL, 0, NULL, 'ALL', uuid());

-- [env.wdr_load_series] 按 WDR 快照序列拉取时间模型与库级计数负载走势
--   读取：snapshot.snapshot、snapshot.snap_global_instance_time（DB_TIME、CPU_TIME、DATA_IO_TIME、NET_SEND_TIME）、snapshot.snap_summary_stat_database（提交、回滚、块读写、临时落盘、死锁）
--   用途：一次查询拉出连续快照的负载曲线，用于构建 24 小时 / 7 天基线、判断故障发作形状（突变、渐变或周期）与时段对比。必须在 postgres 库执行。只读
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

-- [lockwait.root_clues] 阻塞根会话上下文及同事务窗口内已执行的历史 SQL 线索
--   读取：pg_stat_activity、dbe_perf.statement_history（按 session_id 与事务起始时间关联）
--   用途：当锁阻塞根会话处于 idle in transaction 时，追查同一事务窗口内之前已执行的历史语句，帮助定位根事务为何不提交。必须在 postgres 库执行。只读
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

-- [login.account_privs] 当前登录执行账号的权限标志、所属角色组与核心系统 schema 访问权
--   读取：pg_roles（rolname、rolsuper、rolsystemadmin、rolmonitoradmin、roloperatoradmin、rolauditadmin、rolreplication）、pg_auth_members、pg_namespace（判断 dbe_perf 与 snapshot 访问权）
--   用途：登录与环境深挖阶段明确当前执行账号具备哪些只读管理权限，避免在未授权维度盲猜失败原因。必须在 postgres 库执行。只读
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

-- =====================================================================
-- 二、更新 5 条已有脚本（SQL 正文 / 参数定义 / 执行库）
-- =====================================================================

-- [explain.plan_from_history]
--   按编号返回最近八次有计划的执行，以原文、目标库和搜索路径核对绑定值；同条记录带墙钟耗时、顺序及随机扫描行数和返回行数。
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
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'explain.plan_from_history';

-- [topsql.snap_statement]
--   保留每个 SQL 的快照累计榜，在 participant_counters 中追加各节点、执行账号及其累计计数。窗口排行用此列核对参与方与计数的连续性。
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
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'topsql.snap_statement';

-- [topsql.top_sql]
--   保留原累计榜、原排序及 user_name，追加 participant_counters，保存各节点、执行账号及其累计计数供跨端点比较。此前版本的变更为**多取一列 user_name**(执行账号):按 sql_id 聚合后,只有一个账号执行过时给出账号、几个账号都执行过给 NULL, 用于把云平台运维账号的 SQL 排除出业务 Top SQL。筛选、排序不变。只读。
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
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'topsql.top_sql';

-- [wdr.plan_in_window]
--   两种兼容模式均按非空计划正文长度筛选。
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
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.plan_in_window';

-- [wdr.top_sql]
--   按同一 SQL、节点和用户核对两端累计值，完整且单调的计数进入窗口耗时榜。端点缺失或计数倒退的语句另列可见读数。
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
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'wdr.top_sql';

-- =====================================================================
-- 三、导入后自检
-- =====================================================================
-- 应为 155：
--   SELECT count(*) FROM grmp.script_config WHERE scene = 'AGENT';
-- 新增的 20 条应全部在列：
--   SELECT script_name FROM grmp.script_config WHERE script_name IN ('change.config_diff','change.recent_ddl','change.recent_stats','diag.sql_baseline_compare','diag.sql_plan_drift','diag.table_impact','diag.wdr_wait_series','diag.xact_rollback_risk','emergency.snapshot_capture','env.app_connections','env.fingerprint','env.obs_coverage','env.os_runtime','env.scheduled_jobs','env.top_tables','env.version_probe','env.wdr_coverage','env.wdr_load_series','lockwait.root_clues','login.account_privs');
-- 更新应已生效（应返回 0 行；库编码为 UTF8 时 md5 与这里一致）：
--   SELECT c.script_name FROM grmp.script_config c
--     JOIN (VALUES
--     ('explain.plan_from_history', 'e5b4d2752f2a85d3d9de6009dce17325'),
--     ('topsql.snap_statement', '0c4a42e820dc0879e61821adafbf7f00'),
--     ('topsql.top_sql', 'f9bed18dc83c87edc02c3e01dd2c342d'),
--     ('wdr.plan_in_window', 'e5539435565d7c42d474f267d1e32968'),
--     ('wdr.top_sql', '269a46120deba30bbfe59123fc80c9c8')) AS v(name, sum) ON c.script_name = v.name
--    WHERE md5(c.script_content) <> v.sum;
-- 参数定义也一起更新了的（应列出这些脚本、且 parameter_config 与 scripts.sql 里一致）：
--   SELECT script_name, parameter_config FROM grmp.script_config WHERE script_name IN ('-');
-- 执行库应与本版一致（appbusiness 应为 44 条，且都以 dbName 开头）：
--   SELECT count(*) FROM grmp.script_config WHERE scene = 'AGENT' AND database_type = 'appbusiness';
--   SELECT script_name FROM grmp.script_config WHERE scene = 'AGENT' AND database_type = 'appbusiness'
--      AND parameter_config NOT LIKE '[{"key":"dbName",%';     -- 应返回 0 行
