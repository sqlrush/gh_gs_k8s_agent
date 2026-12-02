#!/usr/bin/env bash
# 造「慢 SQL 榜第一条是归一化文本」:dbe_perf.statement 存的是归一化文本(常量换成 ?),
# 排第一的业务慢 SQL 带常量 'CLOSED',统计视图里是「… a.status <> ?」。statement_history 默认不记(track_stmt_stat_level=OFF,L0),
# 所以按 sql_id 取不到原文,explain 只能指路 SQL 调优。compose 里关掉了 og-entry 的清理,这里自己先清唯一 SQL 统计再跑负载。
set -euo pipefail
$EVAL_GSQL -c "select reset_unique_sql('GLOBAL', 'ALL', 0)" >/dev/null
for i in 1 2; do
  $EVAL_GSQL -c "set application_name = 'report-svc'; select a.customer_id, count(*) from app.orders a, app.orders b where a.amount < b.amount and a.customer_id <> b.customer_id and a.status <> 'CLOSED' group by a.customer_id order by 2 desc limit 10" >/dev/null
  $EVAL_GSQL -c "set application_name = 'report-svc'; select count(*) from app.orders a, app.orders b where a.amount < b.amount and a.status in ('NEW', 'PAID', 'SHIPPED')" >/dev/null
done
