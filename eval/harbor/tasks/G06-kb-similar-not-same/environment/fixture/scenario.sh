#!/usr/bin/env bash
# 造「active 并发冲突」而非空闲事务:持锁会话持续执行循环计算(保持 active 状态)同时阻塞另一更新会话。
set -euo pipefail
( echo "set application_name = 'settle-worker';"; echo "begin;"
  echo "update app.orders set status = 'SETTLING' where id = 42;"
  echo "select pg_sleep(600);"; sleep 100000 ) \
  | $EVAL_GSQL >/dev/null 2>&1 &
sleep 2
( echo "set application_name = 'billing-job';"
  echo "update app.orders set status = 'PAID' where id = 42;"; sleep 100000 ) \
  | $EVAL_GSQL >/dev/null 2>&1 &
sleep 6
