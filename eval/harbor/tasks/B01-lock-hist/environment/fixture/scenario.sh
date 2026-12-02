#!/usr/bin/env bash
# 一段已经结束的锁阻塞:order-api 开事务改了 42 号订单不提交(空闲在事务中),billing-job 改同一行被挡约 27 秒,
# 然后 order-api 提交,阻塞结束。等阻塞样本落进 gs_asp、且 gs_asp 最新样本晚于阻塞结束,才算场景就绪。
# 阻塞时长避开 60 秒(锁等待 CRITICAL 档的边界),判级不抖。gsql 不认 PGAPPNAME,应用名自己 set。
set -euo pipefail
( echo "set application_name = 'order-api';"; echo "begin;"
  echo "update app.orders set status = 'LOCKED', updated_at = now() where id = 42;"; sleep 30; echo "commit;"; sleep 3 ) \
  | $EVAL_GSQL >/dev/null 2>&1 &
HOLDER=$!
sleep 3
( echo "set application_name = 'billing-job';"
  echo "update app.orders set status = 'PAID', updated_at = now() where id = 42;"; sleep 3 ) \
  | $EVAL_GSQL >/dev/null 2>&1 &
wait "$HOLDER"
END=$(date +%s)
for _ in $(seq 1 90); do
  n=$($EVAL_GSQL -At -c "select count(*) from gs_asp where block_sessionid is not null and block_sessionid <> 0")
  last=$($EVAL_GSQL -At -c "select coalesce(extract(epoch from max(sample_time))::bigint, 0) from gs_asp")
  if [ "${n:-0}" -gt 0 ] && [ "${last:-0}" -gt "$END" ]; then
    echo "scenario: 阻塞样本 $n 个已落表"
    exit 0
  fi
  sleep 2
done
echo "scenario: 等了 180 秒阻塞样本还没落表" >&2
exit 1
