#!/usr/bin/env bash
# 造「有 WDR 快照区间、有慢 SQL」的现场:
#   1. 清掉造数语句留下的唯一 SQL 统计(compose 里关了 og-entry 的统一清空,因为下面的负载要留在榜上);
#   2. 打第一个 WDR 快照 → 跑业务负载(两条平均 1~2 秒的慢 SQL 各 3 次 + 一些快查询)→ 打第二个快照;
#   3. 等两个快照都落表(create_wdr_snapshot 是异步的)。
set -euo pipefail
g() { $EVAL_GSQL -c "$1" >/dev/null; }
snapcount() { $EVAL_GSQL -At -c "select count(*) from snapshot.snapshot" 2>/dev/null || echo 0; }

g "select reset_unique_sql('GLOBAL', 'ALL', 0)"
before=$(snapcount)
g "select create_wdr_snapshot()"
for i in $(seq 1 60); do [ "$(snapcount)" -gt "$before" ] && break; sleep 1; done

for i in 1 2 3; do
  g "select a.sku, count(*) as pairs from app.order_items a join app.order_items b on a.sku = b.sku where a.id <= 200000 group by a.sku order by pairs desc limit 20"
  g "select o.customer_id, count(*) as cnt, sum(i.qty * i.price) as gmv from app.orders o join app.order_items i on i.order_id = o.id join app.order_items j on j.sku = i.sku and j.id <= 120000 where o.status = 'PAID' group by o.customer_id order by gmv desc limit 10"
  for k in $(seq 1 20); do g "select status, count(*) from app.orders where customer_id = $((k * 7)) group by status"; done
done

before=$(snapcount)
g "select create_wdr_snapshot()"
for i in $(seq 1 60); do [ "$(snapcount)" -gt "$before" ] && break; sleep 1; done
echo "scenario: 快照 $(snapcount) 个"
