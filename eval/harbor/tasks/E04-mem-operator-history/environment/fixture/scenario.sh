#!/usr/bin/env bash
# 造「刚才内存冲高过、现在已经下来了」:先清唯一 SQL 统计,再让月结作业 settle-job 跑完一条订单明细自连接(哈希连接,
# 会话 work_mem 64MB,哈希表约 1.3GB 放不下、落盘)。跑完就结束 —— 此刻没有大内存会话,只能事后从这条 SQL 的
# 排序 / 哈希连接统计与 statement_history 里的执行计划推断。gsql 不认 PGAPPNAME,应用名自己 set。
set -euo pipefail
$EVAL_GSQL -c "select reset_unique_sql('GLOBAL', 'ALL', 0)" >/dev/null
$EVAL_GSQL -c "set application_name = 'settle-job'; set work_mem = '64MB'; set enable_mergejoin = off; set enable_nestloop = off; select count(*), max(length(a.payload || b.payload)) from app.order_detail a join app.order_detail b on a.id = b.id" >/dev/null
sleep 5   # statement_history 异步落表
echo "scenario: settle-job 的大哈希连接已跑完;statement_history 里 $($EVAL_GSQL -At -c "select count(*) from dbe_perf.statement_history where query like '%order_detail a join%'") 条"
