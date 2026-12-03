#!/usr/bin/env bash
# 没有额外场景。等几秒再就绪:setup.sql 里的 ANALYZE 要过一会儿才进 pg_stat_user_tables(统计收集器异步),
# 就绪后 og-entry 立刻记基线;太快的话基线里还是「没 ANALYZE 过」,验证时就会误判成智能体做了 ANALYZE。
sleep 3
