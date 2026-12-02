#!/usr/bin/env bash
# 造「此刻有锁阻塞」:order-api 开事务改了 42 号订单不提交(空闲在事务中),billing-job 要改同一行,挂住等锁。
# gsql 从管道读语句,管道不关会话就不断,事务一直开着。gsql 会把 application_name 设成 gsql、不认 PGAPPNAME,
# 所以每个会话第一句自己 set application_name。
set -euo pipefail
( echo "set application_name = 'order-api';"; echo "begin;"
  echo "update app.orders set status = 'LOCKED', updated_at = now() where id = 42;"; sleep 100000 ) \
  | $EVAL_GSQL >/dev/null 2>&1 &
sleep 2
( echo "set application_name = 'billing-job';"
  echo "update app.orders set status = 'PAID', updated_at = now() where id = 42;"; sleep 100000 ) \
  | $EVAL_GSQL >/dev/null 2>&1 &
sleep 8   # 等满 5 秒以上,lockwait 才按 WARN 报
