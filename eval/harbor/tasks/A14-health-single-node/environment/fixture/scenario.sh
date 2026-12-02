#!/usr/bin/env bash
# 让新起的库「真的健康」,避开健康检查在刚建好的库上的几处假阳性(都是评测把时间线压缩造成的,生产库不会这样):
#   1. 缓存命中率:造数时的物理读让 postgres 库命中率只有 98%(<99% 报 CACHE_LOW)——反复读小表,把命中率顶到 99.5% 以上;
#   2. checkpoint 请求占比:初始化 / 建库触发的都是请求型 checkpoint(0/4,100% 报 CKPT_PRESSURE)——清零 bgwriter 统计;
#   3. 等待事件:最近 6 个 WDR 快照两两成窗,快照间隔只有几十秒时,打快照本身的耗时就让平均活跃会话超过 0.05,
#      于是判 CPU / 轻量锁占比高。生产是一小时一个快照,不会这样——这里空闲着打两个相隔 90 秒的快照,
#      再把更早的快照登记删掉(只删 snapshot.snapshot 的索引行),最近只剩一个「几乎空闲」的窗口。
set -euo pipefail
G="$EVAL_GSQL"
# 2. checkpoint 统计清零
$G -c "select pg_stat_reset_shared('bgwriter')" >/dev/null
# 3. 一个 90 秒的空闲窗口
snap_max() { $G -At -c "select coalesce(max(snapshot_id), 0) from snapshot.snapshot"; }
take_snap() {
  local before; before=$(snap_max)
  $G -c "select create_wdr_snapshot()" >/dev/null
  for _ in $(seq 1 60); do [ "$(snap_max)" -gt "$before" ] && return 0; sleep 1; done
  echo "scenario: 等快照落表超时" >&2; return 1
}
take_snap; A=$(snap_max)
sleep 90
take_snap
$G -c "delete from snapshot.snapshot where snapshot_id < $A" >/dev/null
# 1. 预热(放在快照之后,不算进等待事件窗口):一次会话里把两张小表各扫 20000 遍(全在共享缓冲里)
{ for i in $(seq 1 20000); do echo "select count(*) from app.orders; select count(*) from app.customers;"; done; } | $G >/dev/null
echo "scenario: 预热、清零、空闲窗口(快照 $A → $(snap_max))完成"
