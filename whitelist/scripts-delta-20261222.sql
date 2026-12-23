-- =====================================================================
-- GRMP 诊断脚本白名单 · 增量导入（2026-12-22）
-- =====================================================================
--
-- 适用前提：已导入过上一版的 183 条脚本。本文件只含相对那一版的**增量**，
-- 不要整份重导（整份见同目录 scripts.sql，共 184 条）。
--
-- 从 v1.7.3 升级到 v1.7.4
--
--   新增   1 条 INSERT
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
-- 一、新增 1 条
-- =====================================================================

-- [health.hist_long_xact] 历史长事务及采样覆盖
--   读取：gs_asp（仅落表样本）、pg_database
--   用途：在 postgres 执行。按目标库、节点、会话与事务开始时间归并，先汇总再限明细，统计不依赖 WDR。只读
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

-- =====================================================================
-- 二、更新 0 条已有脚本（SQL 正文 / 参数定义 / 执行库）
-- =====================================================================

-- =====================================================================
-- 三、导入后自检
-- =====================================================================
-- 只数 SQL 脚本：管控 API 登记（scripts-api.sql，script_type = 'API'）也在 scene = 'AGENT' 里，导过它时不加 script_type 条件会多出那些条目。
-- 应为 184：
--   SELECT count(*) FROM grmp.script_config WHERE scene = 'AGENT' AND script_type = 'SQL';
-- 新增的 1 条应全部在列：
--   SELECT script_name FROM grmp.script_config WHERE script_name IN ('health.hist_long_xact');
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
