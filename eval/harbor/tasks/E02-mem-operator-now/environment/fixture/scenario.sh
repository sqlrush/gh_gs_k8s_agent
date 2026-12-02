#!/usr/bin/env bash
# 造「此刻内存冲高」:报表作业 report-job 在跑一条订单明细自连接(强制哈希连接、work_mem 2GB 让哈希表整个留在内存里),
# 连接条件里的 pg_sleep 让它在哈希表建好、进入探测阶段后一直跑着。等会话的哈希上下文长到 1.2GB 以上才就绪
# (健康 / 内存分析的会话算子阈值是 1024MB)。会话一直跑到 trial 结束。gsql 不认 PGAPPNAME,应用名自己 set。
set -euo pipefail
( echo "set application_name = 'report-job';"; echo "set work_mem = '2GB';"
  echo "set enable_mergejoin = off;"; echo "set enable_nestloop = off;"
  echo "select count(*) from app.order_detail a join app.order_detail b on a.id = b.id where (case when a.id = 2000000 then pg_sleep(36000)::text else a.payload || b.payload end) is not null;"
  sleep 100000 ) | $EVAL_GSQL >/dev/null 2>&1 &
for _ in $(seq 1 120); do
  mb=$($EVAL_GSQL -At -c "select coalesce(round(sum(totalsize) / 1024 / 1024), 0) from gs_session_memory_detail where contextname like 'Hash%'")
  if [ "${mb:-0}" -ge 1200 ]; then
    echo "scenario: report-job 的哈希上下文 ${mb}MB,就绪"
    exit 0
  fi
  sleep 3
done
echo "scenario: 等了 6 分钟哈希上下文还没到 1200MB(最后 ${mb:-0}MB)" >&2
exit 1
