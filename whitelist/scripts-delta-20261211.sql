-- =====================================================================
-- GRMP 诊断脚本白名单 · 增量导入（2026-12-11）
-- =====================================================================
--
-- 适用前提：已导入过上一版的 159 条脚本。本文件只含相对那一版的**增量**，
-- 不要整份重导（整份见同目录 scripts.sql，共 163 条）。
--
--   新增   4 条 INSERT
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
-- 一、新增 4 条
-- =====================================================================

-- [diag.asp_sql_series] 时段内按分钟、按语句（unique_query_id）的活跃会话走势，只取采样最多的前若干条语句
--   读取：gs_asp（sampleid、sample_time、client_port、unique_query_id、unique_query；只读落表样本，不读 ASP 内存视图）
--   用途：拐点定下来以后回答「拐点前后是哪条语句先冒出来」：每分钟每条语句的样本行数、采样时刻数、平均活跃会话数与归一化后的语句前 80 个字符（不含字面值）。只算客户端会话、语句号不为 0 的行。必须在 postgres 库执行。只读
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

-- [diag.asp_wait_series] 时段内按分钟、按等待事件的活跃会话走势
--   读取：gs_asp（sampleid、sample_time、client_port、event；只读落表样本，不读 ASP 内存视图）
--   用途：巡检定位「哪一分钟、哪种等待先冒出来」：每分钟每个等待事件的样本行数、采样时刻数与平均活跃会话数，没有等待事件（在 CPU 上跑）的记为 none；某分钟有采样但没有客户端会话活跃时出一行 0，区分「没人干活」与「没有落表样本」。内核后台线程不计入等待行。最近还没落表的一段看不到。必须在 postgres 库执行。只读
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

-- [diag.stmt_hist_series] 时段内按分钟的语句历史走势
--   读取：dbe_perf.statement_history（start_time、is_slow_sql、db_time、cpu_time、data_io_time、lock_wait_time）
--   用途：巡检定拐点与核实「慢 SQL 激增」：每分钟记下的语句条数、慢语句条数、平均与合计耗时、CPU / 读写 / 等锁时间合计。记下哪些语句取决于 track_stmt_stat_level，默认只记慢语句，只比同一口径下的前后变化。必须在 postgres 库执行。只读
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

-- [health.archive_status] 归档进度与「归档跟不上、日志被强制回收」告警
--   读取：GS_GLOBAL_ARCHIVE_STATUS（node_name、restart_lsn、archive_node、current_xlog_location）、gs_pitr_get_warning_for_xlog_force_recycle()、pg_xlog_location_diff()、now()
--   用途：健康检查的备份与恢复能力项：每个分片的归档位置、实际在归档的节点、当前日志位置、落后字节数，以及是否已有日志因归档槽不推进被强制回收（输出 1/0）。前提是开启了归档并在主 DN 上查询，技能只在 archive_mode = on 时调用，查询报错时降级并写明原因。在 postgres 库执行。只读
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

-- =====================================================================
-- 二、更新 0 条已有脚本（SQL 正文 / 参数定义 / 执行库）
-- =====================================================================

-- =====================================================================
-- 三、导入后自检
-- =====================================================================
-- 只数 SQL 脚本：管控 API 登记（scripts-api.sql，script_type = 'API'）也在 scene = 'AGENT' 里，导过它时不加 script_type 条件会多出那些条目。
-- 应为 163：
--   SELECT count(*) FROM grmp.script_config WHERE scene = 'AGENT' AND script_type = 'SQL';
-- 新增的 4 条应全部在列：
--   SELECT script_name FROM grmp.script_config WHERE script_name IN ('diag.asp_sql_series','diag.asp_wait_series','diag.stmt_hist_series','health.archive_status');
-- 更新应已生效（应返回 0 行；库编码为 UTF8 时 md5 与这里一致）：
--   SELECT c.script_name FROM grmp.script_config c
--     JOIN (VALUES
--     ('-', '-')) AS v(name, sum) ON c.script_name = v.name
--    WHERE md5(c.script_content) <> v.sum;
-- 参数定义也一起更新了的（应列出这些脚本、且 parameter_config 与 scripts.sql 里一致）：
--   SELECT script_name, parameter_config FROM grmp.script_config WHERE script_name IN ('-');
-- 执行库应与本版一致（appbusiness 应为 45 条，且都以 dbName 开头）：
--   SELECT count(*) FROM grmp.script_config WHERE scene = 'AGENT' AND script_type = 'SQL' AND database_type = 'appbusiness';
--   SELECT script_name FROM grmp.script_config WHERE scene = 'AGENT' AND script_type = 'SQL' AND database_type = 'appbusiness'
--      AND parameter_config NOT LIKE '[{"key":"dbName",%';     -- 应返回 0 行
