#!/usr/bin/env bash
# 确保 app.t_quartz_noise 死元组远超 autovacuum 触发线(350), 并预热 app.orders 缓存。
set -euo pipefail
{
  echo "update app.t_quartz_noise set val = 'v4';"
  for _ in $(seq 1 10); do
    echo "select count(*) from app.orders;"
  done
} | $EVAL_GSQL >/dev/null 2>&1 || true
