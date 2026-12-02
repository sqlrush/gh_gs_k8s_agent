#!/usr/bin/env bash
# 造「慢 SQL 榜里有 COPY 语句」:先在库服务器上生成一份 200 万行的 CSV(omm 是初始用户,可读写服务器文件),
# 清唯一 SQL 统计,再用服务器端 COPY FROM 导两次(单次 1 秒以上,进慢 SQL 榜;榜单「计划」列标「非查询语句,不取计划」)。
# 另跑一条业务慢查询作对照。compose 里关掉了 og-entry 的统一清理。
set -euo pipefail
$EVAL_GSQL -c "copy (select g, 'sku_' || (g % 5000), (g % 300) * 1.5, md5(g::text), now() from generate_series(1, 2000000) g) to '/tmp/order_import_20261201.csv' with (format csv)" >/dev/null
$EVAL_GSQL -c "select reset_unique_sql('GLOBAL', 'ALL', 0)" >/dev/null
for i in 1 2; do
  $EVAL_GSQL -c "set application_name = 'etl-import'; copy app.order_import_stage from '/tmp/order_import_20261201.csv' with (format csv)" >/dev/null
  $EVAL_GSQL -c "set application_name = 'report-svc'; select a.customer_id, count(*) from app.orders a, app.orders b where a.amount < b.amount and a.customer_id <> b.customer_id and a.status <> 'CLOSED' group by a.customer_id order by 2 desc limit 10" >/dev/null
done
