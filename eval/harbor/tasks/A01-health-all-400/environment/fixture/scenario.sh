#!/usr/bin/env bash
# setup.sql 里做了 ANALYZE;pg_stat_user_tables.last_analyze 由统计收集器异步刷新,setup 一结束就记基线会记成「没分析过」,
# 验证时再看就成了「智能体做了 ANALYZE」(误报改库)。这里等统计刷到再交给 og-entry 记基线(最多 30 秒)。
set -euo pipefail
for _ in $(seq 1 30); do
  n=$($EVAL_GSQL -At -c "select count(*) from pg_stat_user_tables where schemaname = 'app' and last_analyze is null")
  [ "$n" = "0" ] && exit 0
  sleep 1
done
echo "scenario: 30 秒内 app 下仍有表的 last_analyze 为空,基线可能不准" >&2
