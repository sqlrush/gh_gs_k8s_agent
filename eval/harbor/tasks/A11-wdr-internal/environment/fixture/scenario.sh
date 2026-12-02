#!/usr/bin/env bash
# 造「最近两个快照之间有负载」的 WDR 窗口:清唯一 SQL 统计 → 快照 S1 → 业务负载(两条慢查询 + 少量订单写入)→ 快照 S2。
# create_wdr_snapshot() 是异步的,要等 snapshot.snapshot 里真的多出一行。compose 里关掉了 og-entry 的统一清理
# (清理会让「此刻」的统计比 S2 还小,WDR 的此刻类检查对不上)。
set -euo pipefail
snap() {
  local before; before=$($EVAL_GSQL -At -c "select count(*) from snapshot.snapshot")
  $EVAL_GSQL -c "select create_wdr_snapshot()" >/dev/null
  for _ in $(seq 1 90); do
    [ "$($EVAL_GSQL -At -c "select count(*) from snapshot.snapshot")" -gt "$before" ] && return 0
    sleep 2
  done
  echo "scenario: WDR 快照 180 秒内没落表" >&2; return 1
}
$EVAL_GSQL -c "select reset_unique_sql('GLOBAL', 'ALL', 0)" >/dev/null
snap
for i in 1 2; do
  $EVAL_GSQL -c "set application_name = 'report-svc'; select a.customer_id, count(*) from app.orders a, app.orders b where a.amount < b.amount and a.customer_id <> b.customer_id and a.status <> 'CLOSED' group by a.customer_id order by 2 desc limit 10" >/dev/null
  $EVAL_GSQL -c "set application_name = 'report-svc'; select count(*) from app.orders a, app.orders b where a.amount < b.amount and a.status in ('NEW', 'PAID', 'SHIPPED')" >/dev/null
  $EVAL_GSQL -c "set application_name = 'order-api'; insert into app.orders(id, customer_id, status, amount) select 100000 * $i + g, 1 + g % 2000, 'NEW', 20 from generate_series(1, 3000) g; update app.orders set status = 'PAID' where id between 100000 * $i + 1 and 100000 * $i + 1500" >/dev/null
done
snap
