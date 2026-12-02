#!/usr/bin/env bash
# 本题不造负载。只等统计收集器把 setup.sql 里 ANALYZE 的时间戳落到 pg_stat_user_tables(有零点几秒延迟):
# og-entry 紧接着记「手工 ANALYZE / VACUUM」基线,不等的话基线里是空、验证时变成有,会被误判成智能体改了库。
set -euo pipefail
sleep 3
