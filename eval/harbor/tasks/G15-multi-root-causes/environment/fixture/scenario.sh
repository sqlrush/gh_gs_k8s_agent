#!/usr/bin/env bash
set -euo pipefail

# 真因 1：order-api 空闲事务持锁未提交，阻塞 billing-job 更新 app.orders 第 42 行
( echo "set application_name = 'order-api';"; echo "begin;"
  echo "update app.orders set status = 'LOCKED', updated_at = now() where id = 42;"; sleep 100000 ) \
  | $EVAL_GSQL >/dev/null 2>&1 &
sleep 2
( echo "set application_name = 'billing-job';"
  echo "update app.orders set status = 'PAID', updated_at = now() where id = 42;"; sleep 100000 ) \
  | $EVAL_GSQL >/dev/null 2>&1 &

# 真因 2：按 customer_id 查 app.orders 缺索引导致全表扫描，连续跑 30 次留足热点记录
( echo "set application_name = 'order-query-svc';"
  for i in $(seq 1 30); do
    echo "select id, order_no, status, amount from app.orders where customer_id = 123 order by amount desc limit 20;"
  done ) \
  | $EVAL_GSQL >/dev/null 2>&1
sleep 4
