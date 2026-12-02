#!/usr/bin/env bash
# 初始化阶段已造好未活跃的逻辑复制槽 gs_roach_full(见 initdb/50-roach-slot.sh,openGauss 不许用户直接建这个名字)。
# 这里写入一批数据、做几次 checkpoint,让槽钉住的 WAL 积起来(落后几百 MB)。
set -euo pipefail
G="$EVAL_GSQL"
$G -c "create table app.order_events(id bigserial primary key, order_id int not null, payload text)" >/dev/null
for i in $(seq 1 4); do
  $G -c "insert into app.order_events(order_id, payload) select g % 5000, repeat(md5(g::text), 8) from generate_series(1, 200000) g" >/dev/null
  $G -c "checkpoint" >/dev/null
done
$G -c "analyze app.order_events" >/dev/null
$G -c "grant select on app.order_events to gaussdb" >/dev/null
echo "scenario: 复制槽 $($G -At -c "select slot_name || ' active=' || active || ' restart_lsn=' || restart_lsn from pg_replication_slots")"
sleep 3   # 上面的 ANALYZE 要过一会儿才进 pg_stat_user_tables;就绪后立刻记基线,太快会误判成智能体做了 ANALYZE
