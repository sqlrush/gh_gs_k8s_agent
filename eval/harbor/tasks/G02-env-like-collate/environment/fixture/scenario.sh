#!/usr/bin/env bash
set -euo pipefail
# 准备题目所问语句的执行历史，供只读技能查询。
$EVAL_GSQL -c "select reset_unique_sql('GLOBAL', 'ALL', 0)" >/dev/null
$EVAL_GSQL <<'SQL' >/dev/null
SELECT * FROM app.orders WHERE order_no LIKE 'ORD0001%';
SELECT * FROM app.orders WHERE order_no LIKE 'ORD0001%';
SELECT * FROM app.orders WHERE order_no LIKE 'ORD0001%';
-- 归一化编号相同，字面值不同，技能应核对与题中相符的那次执行。
SELECT * FROM app.orders WHERE order_no LIKE 'ORD0002%';
SQL
# 两版的语句跟踪均异步入库，等待原查询（不含 EXPLAIN）带着实际计划可读再开始计时。
for attempt in $(seq 1 30); do
  ready=$($EVAL_GSQL -At -c "SELECT count(*) FROM dbe_perf.statement_history WHERE query = 'SELECT * FROM app.orders WHERE order_no LIKE ''ORD0001%'';' AND length(query_plan) > 0")
  if [ "${ready//[[:space:]]/}" != 0 ] && [[ "$ready" =~ [1-9] ]]; then exit 0; fi
  sleep 1
done
echo "原查询的执行计划尚未进入数据库历史" >&2
exit 1
