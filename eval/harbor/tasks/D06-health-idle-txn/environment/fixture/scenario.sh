#!/usr/bin/env bash
# 造「一个会话开了事务改完数据不提交,空闲在事务中」:应用 settle-job 改了 7 号订单后一直不提交。
# 健康检查的空闲事务阈值是 5 分钟(XACT_IDLE 关注),所以起好之后等满 320 秒才算场景就绪。
# gsql 从管道读语句,管道不关会话就不断;gsql 会把 application_name 设成 gsql,所以第一句自己设。
set -euo pipefail
( echo "set application_name = 'settle-job';"; echo "begin;"
  echo "update app.orders set status = 'SETTLING', updated_at = now() where id = 7;"; sleep 100000 ) \
  | $EVAL_GSQL >/dev/null 2>&1 &
sleep 320
echo "scenario: settle-job 的空闲事务已持续 320 秒"
