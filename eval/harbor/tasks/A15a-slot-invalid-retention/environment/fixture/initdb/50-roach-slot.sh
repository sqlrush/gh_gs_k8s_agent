#!/usr/bin/env bash
# 镜像初始化阶段(/docker-entrypoint-initdb.d,临时实例只听 127.0.0.1)执行:造一个名叫 gs_roach_full 的**物理**复制槽,保留位置无效(restart_lsn 为空)。
#
# 为什么这么绕:openGauss 不许用户建 gs_roach 开头的槽(SQL 函数与复制协议都报「internally reserverd」),
# 这个名字留给备份软件 Roach 自己用。现场的槽就是 Roach 建的;评测只能这样仿出来:
#   1. 用普通名字 roach_tmp_full 建一个物理槽(没有备机连上,restart_lsn 一直为空 —— 不保留 WAL);
#   2. 停临时实例(停机时槽的状态落盘到 pg_replslot/<槽名>/state);
#   3. 把 state 里的槽名改成 gs_roach_full、重算 CRC32C(覆盖 slotdata,即第 16 字节起到文件尾),换个目录名放回去;
#   4. 再起临时实例,入口脚本照常走完初始化;正式实例启动时从磁盘把 gs_roach_full 载入(载入时不查名字)。
set -euo pipefail
export PATH=/usr/local/opengauss/bin:$PATH LD_LIBRARY_PATH=/usr/local/opengauss/lib
SLOTS="$PGDATA/pg_replslot"
gsql -d postgres -U omm -At -c "select * from pg_create_physical_replication_slot('roach_tmp_full', false)" >/dev/null
gs_ctl stop -D "$PGDATA" -m fast -w >/dev/null
mkdir -p "$SLOTS/gs_roach_full"
perl -e '
  use strict;
  my ($src, $dst, $name) = @ARGV;
  open(my $in, "<:raw", $src) or die "读不了 $src: $!"; local $/; my $b = <$in>; close $in;
  # 先用原文件自校验:算出来的 CRC32C 要等于文件里存的,才说明偏移与算法对
  my @t; for my $i (0..255) { my $c = $i; for (1..8) { $c = ($c & 1) ? (($c >> 1) ^ 0x82F63B78) : ($c >> 1); } $t[$i] = $c; }
  sub crc { my $c = 0xFFFFFFFF; for my $x (unpack("C*", $_[0])) { $c = $t[($c ^ $x) & 0xFF] ^ ($c >> 8); } return $c ^ 0xFFFFFFFF; }
  my $stored = unpack("V", substr($b, 4, 4));
  crc(substr($b, 16)) == $stored or die "state 文件校验对不上,布局与预期不同,放弃改名";
  substr($b, 16, 64) = pack("a64", $name);
  substr($b, 4, 4) = pack("V", crc(substr($b, 16)));
  for my $f ($dst, "$dst.backup") { open(my $out, ">:raw", $f) or die "写不了 $f: $!"; print $out $b; close $out; }
' "$SLOTS/roach_tmp_full/state" "$SLOTS/gs_roach_full/state" gs_roach_full
chmod 700 "$SLOTS/gs_roach_full"; chmod 600 "$SLOTS/gs_roach_full/state" "$SLOTS/gs_roach_full/state.backup"
rm -rf "$SLOTS/roach_tmp_full"
gs_ctl -D "$PGDATA" -o "-c listen_addresses='127.0.0.1' -p ${PGPORT:-5432}" -w start >/dev/null
echo "50-roach-slot: 已造好物理复制槽 gs_roach_full(未活跃,保留位置无效)"
