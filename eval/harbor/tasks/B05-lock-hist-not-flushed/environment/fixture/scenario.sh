#!/usr/bin/env bash
# 与 B01 同一段已结束的锁阻塞(order-api 持锁约 30 秒、billing-job 被挡约 27 秒),但活跃会话采样用默认参数:
# 内存里攒满 asp_sample_num(默认 100000)个样本才落表,整个 trial 期间 gs_asp 都是空的 —— 那段样本只在内存里。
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
n=$($EVAL_GSQL -At -c "select count(*) from gs_asp")
echo "scenario: 阻塞已结束,gs_asp 里样本 $n 个(应为 0:还没落表)"
