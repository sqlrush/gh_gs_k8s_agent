#!/usr/bin/env bash
# 造「WDR 窗口里有并行执行的 SQL」:清唯一 SQL 统计 → 快照 S1 → 负载 → 快照 S2。
#   报表 bi-report 按店铺汇总事件流水,会话开 query_dop=4(SMP 并行,lite 版实测可用),跑 14 次(合计耗时约 4.7 秒,
#   窗口内 DB time 第一);dbe_perf.statement 里它的 CPU 时间约为耗时的 3.9 倍(并行线程的 CPU 都记在这条语句上),
#   WDR 元凶行写「CPU 时间/耗时 3xx%(并行执行时可超过 100%)」;另有一条串行业务慢查询(约 2.4 秒)作对照。
#   compose 里关掉了 og-entry 的统一清理。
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
for i in $(seq 1 14); do
  $EVAL_GSQL -c "set application_name = 'bi-report'; set query_dop = 4; select shop_id, count(*), max(md5(payload || id::text || md5(payload))) from app.order_events group by shop_id order by 2 desc limit 20" >/dev/null
done
for i in 1; do
  $EVAL_GSQL -c "set application_name = 'report-svc'; select a.customer_id, count(*) from app.orders a, app.orders b where a.amount < b.amount and a.customer_id <> b.customer_id and a.status <> 'CLOSED' group by a.customer_id order by 2 desc limit 10" >/dev/null
done
snap
