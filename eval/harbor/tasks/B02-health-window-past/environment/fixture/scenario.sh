#!/usr/bin/env bash
# 造「过去一段时间里跑过批量任务」,让时段体检的可回看维度(负载、事务、IO、等待、Top SQL)有数可算:
#   - 后台每 30 秒打一个 WDR 快照(一直打到 trial 结束)。用户问「5 分钟前到 1 分钟前」时,1 分钟前之后一定有快照,
#     评估窗口的终点就是那个快照(在过去),锁维照 1.5.5 的口径是「回看不了」;起点包不住时脚本会说明少了哪段;
#   - 后台一直跑一个批量任务:批量结算(更新一批订单)+ 汇总查询,每秒一轮;
#   - 等 200 秒再算就绪,让「5 分钟前到 1 分钟前」大部分落在库的生命周期里。
set -euo pipefail
G="$EVAL_GSQL"
( while true; do $G -c "select create_wdr_snapshot()" >/dev/null 2>&1 || true; sleep 30; done ) >/dev/null 2>&1 &
( echo "set application_name = 'batch-settle';"
  while true; do
    echo "update app.orders set status = case when status = 'PAID' then 'SETTLED' else 'PAID' end, updated_at = now() where id % 50 = $((RANDOM % 50));"
    echo "select c.level, count(*), sum(o.amount) from app.orders o join app.customers c on c.id = o.customer_id group by c.level;"
    sleep 1
  done ) | $G >/dev/null 2>&1 &
sleep 200
echo "scenario: 快照每 30 秒一个、批量任务在跑,已持续 200 秒"
