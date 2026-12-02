#!/usr/bin/env bash
# 初始化阶段已造好物理复制槽 gs_roach_full(见 initdb/50-roach-slot.sh):没有备机连上,restart_lsn 为空,不保留 WAL。
# 这里只写一点业务数据,不让 WAL 有意义的堆积 —— 这个槽不是风险。
set -euo pipefail
G="$EVAL_GSQL"
echo "scenario: 复制槽 $($G -At -c "select slot_name || ' type=' || slot_type || ' active=' || active || ' restart_lsn=[' || coalesce(restart_lsn::text, '') || ']' from pg_replication_slots")"
