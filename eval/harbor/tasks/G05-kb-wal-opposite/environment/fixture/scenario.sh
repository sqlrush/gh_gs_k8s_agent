#!/usr/bin/env bash
# 造真实的高频小事务逐行提交写入压力：每条 INSERT 独立自动提交，推高提交计数、WAL 写入与高频单行写入 SQL。
set -euo pipefail

# 阶段 1：前置同步提交 1,200 次独立单行事务（每条语句自动提交一次事务，约 1-2s 完成）
{
  echo "set application_name = 'batch-sync-job';"
  for i in $(seq 1 1200); do
    echo "insert into app.order_batch_log(order_id, payload) values ($(( (i % 5000) + 1 )), 'row-commit-${i}');"
  done
} | $EVAL_GSQL >/dev/null 2>&1 || true

# 阶段 2：后台持续逐行小事务提交（每 0.2s 提交 20 条独立事务），使诊断采样窗口内保持真实 WAL 写入与高频提交
(
  seq_id=2000
  while true; do
    {
      echo "set application_name = 'batch-sync-job';"
      for _ in $(seq 1 20); do
        seq_id=$((seq_id + 1))
        echo "insert into app.order_batch_log(order_id, payload) values ($(( (seq_id % 5000) + 1 )), 'row-commit-${seq_id}');"
      done
    } | $EVAL_GSQL >/dev/null 2>&1 || break
    sleep 0.2
  done
) >/dev/null 2>&1 &
sleep 1
