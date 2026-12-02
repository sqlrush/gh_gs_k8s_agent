#!/usr/bin/env bash
# 造「慢 SQL 榜里混有审计平台的查询、且耗时占比高」。compose 里关掉了 og-entry 的统一清理,这里先清唯一 SQL 统计再跑负载:
#   业务慢 SQL 一条(订单表非等值自连接,单次约 1.5~2.5 秒,应用 report-svc),跑 2 次;
#   审计平台查询一条(pg_query_audit 查近一天审计日志,用 pg_sleep 稳在单次 1.2 秒以上,应用 audit-platform),跑 10 次,
#   合计 12 秒以上、占本榜总耗时 10% 以上 —— 1.5.5 的慢 SQL 脚本把它排除出业务榜,另起一句「审计日志查询占用资源较多…」。
set -euo pipefail
$EVAL_GSQL -c "select reset_unique_sql('GLOBAL', 'ALL', 0)" >/dev/null
for i in 1 2; do
  $EVAL_GSQL -c "set application_name = 'report-svc'; select a.customer_id, count(*) from app.orders a, app.orders b where a.amount < b.amount and a.customer_id <> b.customer_id and a.status <> 'CLOSED' group by a.customer_id order by 2 desc limit 10" >/dev/null
done
for i in $(seq 1 10); do
  $EVAL_GSQL -c "set application_name = 'audit-platform'; select count(*), pg_sleep(1.2) from pg_query_audit(now() - interval '1 day', now())" >/dev/null
done
