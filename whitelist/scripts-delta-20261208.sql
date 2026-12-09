-- =====================================================================
-- GRMP 诊断脚本白名单 · 增量导入（2026-12-08）
-- =====================================================================
--
-- 适用前提：已导入过上一版的 155 条脚本。本文件只含相对那一版的**增量**，
-- 不要整份重导（整份见同目录 scripts.sql，共 159 条）。
--
-- 从 agent-v1.6.0 升级到 agent-v1.6.1;更早的版本请改用同目录 scripts-align.sql 一次对齐
--
--   新增   4 条 INSERT
--   更新   3 条 UPDATE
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
-- 一、新增 4 条
-- =====================================================================

-- [config.db_role_settings] 库级、用户级参数覆盖（ALTER DATABASE / ROLE … SET 落下的默认值），每个参数一行
--   读取：pg_db_role_setting（setdatabase、setrole、setconfig）、pg_database、pg_get_userbyid()
--   用途：参数体检补上 pg_settings 看不到的库级、用户级覆盖（例如对某个库关掉 nestloop、对某个应用账号调大 work_mem），并标出作用于哪个库、哪个用户；这类默认值在新建连接时生效。pg_db_role_setting 是共享系统表，在 postgres 库执行即可。只读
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

-- [diag.asp_app_series] 时段内按分钟、按应用的活跃会话走势
--   读取：gs_asp（sampleid、sample_time、databaseid、client_port、application_name；只读落表样本，不读 ASP 内存视图）、pg_database
--   用途：回看历史上活跃会话怎么走、连接风暴是哪个应用从哪一分钟起来的：每分钟每个应用的样本行数、采样时刻数与平均活跃会话数，内核后台线程不计入应用行。ASP 只采活跃会话，空闲连接（state = idle）不在内，回答不了连接总数的走势；最近还没落表的一段看不到。必须在 postgres 库执行。只读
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

-- [health.standby_replay] 备库侧的已接收、已回放位置，最后回放事务的时间与接收线程状态
--   读取：pg_is_in_recovery()、pg_last_xlog_receive_location()、pg_last_xlog_replay_location()、pg_last_xact_replay_timestamp()、pg_stat_get_wal_receiver()（接收线程数与明细）、pg_settings（max_standby_streaming_delay、recovery_min_apply_delay、enable_dcf）
--   用途：连到备库时回答「卡在接收、落盘还是回放」：备库已接收与已回放位置、未回放字节，最后回放事务在主库的提交时间与距今秒数，接收线程在不在及其状态。主库上照常执行、不报错，is_standby 为 0、其余位置列为空，技能据此判「不是备库」。在 postgres 库执行。只读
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

-- [vacuum.table_freeze_age] 业务库事务号年龄最高的表与分区（冻结水位下钻到表）
--   读取：pg_class（relfrozenxid64、reltoastrelid、reloptions）、pg_partition（一级、二级分区的 relfrozenxid64）、pg_namespace、pg_settings（autovacuum_freeze_max_age）、pg_stat_all_tables（最近清理时间）、txid_current_snapshot()、pg_relation_size()、pg_partition_size()
--   用途：库级冻结水位偏高时找出拖着水位的表：按表、按一级与二级分区排事务号年龄（TOAST 并到所属表、取较老者），给出 autovacuum_freeze_max_age、表大小与最近清理时间，便于只对这几张表在低峰期手工 VACUUM FREEZE。先只用系统表排序截断，只对前 limit 行取大小。切到业务库执行（appbusiness，带 dbName），兼容 A 与 M/B 模式。只读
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

-- =====================================================================
-- 二、更新 3 条已有脚本（SQL 正文 / 参数定义 / 执行库）
-- =====================================================================

-- [env.app_connections]
--   **在原有列后加三列**:每组里最早、最晚建立的连接已连秒数(oldest_conn_sec、newest_conn_sec),以及空闲会话自进入空闲以来的最长秒数(max_idle_sec,只有 state = idle 那一组有值,其余为 0),用来区分长连接 / 连接池与连接风暴。 原有列、分组、排序不变。在 postgres 库执行。只读。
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
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'env.app_connections';

-- [env.top_tables]
--   **候选集多并一批按实际总大小取的表**:原先候选只按本体页数、估算行数粗筛前 GREATEST(limit×3, 50) 张,大字段(TOAST)或索引占大头、本体很小的表进不了候选,「最大的表」里列不出来(relpages 是统计估值,只插入的表 TOAST 子表可能从没 VACUUM、relpages 一直是 0)。 现在再按 pg_total_relation_size(含 TOAST 与索引,分区表汇总各分区)取前 GREATEST(limit×3, 50) 张并入候选,与最终排序同一口径。 输出列、列序、类型与最终排序不变;业务库每张用户表各取一次文件大小。切到业务库执行(appbusiness,带 dbName),兼容 A 与 M/B 模式。只读。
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
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'env.top_tables';

-- [health.replication]
--   **在原有五列后加列**:主库当前写入位置(备库上为空),各备库已发送、已写入、已落盘、已回放与已接收位置,以及分段字节差 —— 发送段(主库当前 − 已发送)、写入段(已发送 − 已写入)、落盘段(已写入 − 已落盘)、回放段(已落盘 − 已回放)、网络段(已发送 − 已接收)。 原有五列的名字与语义不变(lag_bytes 仍是已发送 − 已回放);详细位置只有 sysadmin / monadmin 看得到,其余账号为空。在 postgres 库执行。只读。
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
       last_modify_user = '999999999',
       last_modify_time = now()
 WHERE script_name = 'health.replication';

-- =====================================================================
-- 三、导入后自检
-- =====================================================================
-- 应为 159：
--   SELECT count(*) FROM grmp.script_config WHERE scene = 'AGENT';
-- 新增的 4 条应全部在列：
--   SELECT script_name FROM grmp.script_config WHERE script_name IN ('config.db_role_settings','diag.asp_app_series','health.standby_replay','vacuum.table_freeze_age');
-- 更新应已生效（应返回 0 行；库编码为 UTF8 时 md5 与这里一致）：
--   SELECT c.script_name FROM grmp.script_config c
--     JOIN (VALUES
--     ('env.app_connections', '7f6ebb7e8153ebdb691ca6e83510700e'),
--     ('env.top_tables', 'ccd6316d3cb7eeef20cf5726a556438b'),
--     ('health.replication', '5f58857232c13a393b87407eb1f20772')) AS v(name, sum) ON c.script_name = v.name
--    WHERE md5(c.script_content) <> v.sum;
-- 参数定义也一起更新了的（应列出这些脚本、且 parameter_config 与 scripts.sql 里一致）：
--   SELECT script_name, parameter_config FROM grmp.script_config WHERE script_name IN ('-');
-- 执行库应与本版一致（appbusiness 应为 45 条，且都以 dbName 开头）：
--   SELECT count(*) FROM grmp.script_config WHERE scene = 'AGENT' AND database_type = 'appbusiness';
--   SELECT script_name FROM grmp.script_config WHERE scene = 'AGENT' AND database_type = 'appbusiness'
--      AND parameter_config NOT LIKE '[{"key":"dbName",%';     -- 应返回 0 行
