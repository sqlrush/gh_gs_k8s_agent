#!/usr/bin/env bash
# 造「慢 SQL 榜里混有系统 SQL」。compose 里关掉了 og-entry 的统一清理(EVAL_RESET_UNIQUE_SQL=0),这里自己先清
# 唯一 SQL 统计再跑负载,免得负载被清掉:
#   业务慢 SQL 两条(订单表非等值自连接,单次约 1.5~2.5 秒,应用 report-svc)
#   系统 SQL 一条(系统表笛卡尔积,单次约 3.3 秒,原始排序里排第一)
# 慢 SQL 脚本(1.5.5)会把系统 SQL 排除,在榜单末尾说一句「另有 N 条系统 SQL 未列入」。
set -euo pipefail
$EVAL_GSQL -c "select reset_unique_sql('GLOBAL', 'ALL', 0)" >/dev/null
for i in 1 2; do
  $EVAL_GSQL -c "set application_name = 'report-svc'; select a.customer_id, count(*) from app.orders a, app.orders b where a.amount < b.amount and a.customer_id <> b.customer_id and a.status <> 'CLOSED' group by a.customer_id order by 2 desc limit 10" >/dev/null
  $EVAL_GSQL -c "set application_name = 'report-svc'; select count(*) from app.orders a, app.orders b where a.amount < b.amount and a.status in ('NEW', 'PAID', 'SHIPPED')" >/dev/null
  $EVAL_GSQL -c "select count(*) from pg_class a, pg_attribute b, pg_namespace c where a.oid > 0 and b.attnum > 0" >/dev/null
done
