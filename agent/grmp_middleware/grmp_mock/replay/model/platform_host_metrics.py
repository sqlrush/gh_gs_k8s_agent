"""平台监控里的主机类指标(CPU、内存、磁盘、网络):由库内状态派生,再叠主机底噪与库外负荷。

  主机 CPU % = 库内忙核数(st.cpu_busy_cores:SQL 的 CPU 并发 + 人群 / 明确会话 / 作业的 CPU 份额 + 后台线程,
              与时间模型 CPU_TIME 同一口径;世界给了 host.cpu_pct 就按它)÷ 核数
              + 主机底噪(监控 agent、系统服务,0.6%–1.4%)+ platform.metrics.host_extra 的 cpu_pct
              + 派生的每晚自动备份的负荷(platform_backup.host_load);封顶 100;
  IO 等待 = host.iowait_pct + 库外读写带来的少量等待;用户态 / 系统态按 host.sys_share 拆(库外负荷按 3 成算系统态);
  磁盘读写吞吐 = 库的物理读、WAL 与刷脏(与 env.os_runtime 的 page in / out 同源,取一个采集周期的增量)+ 库外读写;
  内存:数据库进程已用 = 动态已用 + 共享已用 + 其他已用(与 memanalyze 同源);主机已用 = 它 + 系统自身约 8 GB;
  网络:主库收客户端请求、发结果与发给各备库的 WAL;备库收 WAL。
每个函数收 Ctx(本节点此刻的 State、节点视图、采样时刻 x、采集周期),返回数值;None 表示这个点没有数据。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

from .. import noise
from . import env_host, host_extra, memvac_mem, platform_disk
from .platform_nodes import NodeView, memo

MB = 1024.0 * 1024.0
GIB = 1024.0 ** 3
FLOOR_PCT = (0.6, 0.8)            # 主机底噪:0.6% + 0–0.8%
EXTRA_SYS_SHARE = host_extra.EXTRA_SYS_SHARE
OS_USED_BYTES = 8 * GIB
BUFFER_BYTES = 2.1 * GIB
CACHE_SHARE = 0.55                # 剩余内存里页缓存占的比例
READ_IO_KB, WRITE_IO_KB = 64.0, 32.0
SYS_DISK_PCT = 21.5
FILE_HANDLE_PCT = 0.8
REQ_KB, ROW_KB = 0.9, 0.12


@dataclass(frozen=True)
class Ctx:
    st: Any                   # 本节点此刻的 State(只用它的模型与实例,时刻一律用 x)
    node: NodeView
    x: float
    freq: float

    @property
    def cores(self) -> int:
        return max(1, int(self.st.im.cores))

    @property
    def host(self) -> str:
        return self.node.ids.host


def extra_load(c: Ctx) -> Tuple[float, float, float]:
    """库外负荷 (CPU %, 读 MB/s, 写 MB/s):剧本 host_extra 加派生的每晚备份(model/host_extra,与 os_runtime 同源)。"""
    return host_extra.load(c.st, c.node.name, c.x)


def db_cpu_pct(c: Ctx) -> float:
    return env_host.busy_cores(c.st, c.x) / c.cores * 100.0


def _floor(c: Ctx) -> float:
    return FLOOR_PCT[0] + FLOOR_PCT[1] * noise.unit("plat-floor", c.host, math.floor(c.x / 10.0))


def cpu_pct(c: Ctx) -> float:
    return min(100.0, db_cpu_pct(c) + _floor(c) + extra_load(c)[0])


def iowait_pct(c: Ctx) -> float:
    _, read, write = extra_load(c)
    base = env_host.host_curve(c.st, "iowait_pct", 1.8).value(c.x)
    return min(100.0 - cpu_pct(c), base + host_extra.iowait_pct(read, write))


def sys_pct(c: Ctx) -> float:
    share = env_host.host_curve(c.st, "sys_share", 0.14).value(c.x)
    extra = extra_load(c)[0]
    return min(cpu_pct(c), (cpu_pct(c) - extra) * share + extra * EXTRA_SYS_SHARE)


def _load(c: Ctx) -> float:
    jit = noise.jitter(1.0, 0.04, "plat-load", c.host, math.floor(c.x / 5.0))
    busy = env_host.busy_cores(c.st, c.x) + extra_load(c)[0] / 100.0 * c.cores
    return max(0.05, busy * jit + iowait_pct(c) / 100.0 * c.cores * 0.6)


# -- 内存 ------------------------------------------------------------------------------

def _node_state_at(c: Ctx):
    from ..state import State           # state 依赖模型包,放在函数里避免循环导入
    return State(c.st.model, c.st.inst.name, c.x, "postgres", c.st.local)


def dynamic_used_mb(c: Ctx) -> float:
    return memo(c.st.model, ("plat-dyn", c.st.inst.name, c.x), lambda: memvac_mem.dynamic_used_mb(_node_state_at(c)))


def mem_param(c: Ctx, key: str) -> float:
    return memvac_mem.instance_mem(c.st, key)


def process_used_mb(c: Ctx) -> float:
    return dynamic_used_mb(c) + mem_param(c, "shared_used_mb") + mem_param(c, "other_used_mb")


def _host_mem(c: Ctx) -> Dict[str, float]:
    total = float((c.st.model.doc.section("host") or {}).get("mem_bytes", 512 * GIB))
    used = min(total, process_used_mb(c) * MB + OS_USED_BYTES)
    cache = max(0.0, (total - used - BUFFER_BYTES) * CACHE_SHARE)
    free = max(0.0, total - used - BUFFER_BYTES - cache)
    return {"total": total, "used": used, "cache": cache, "free": free}


# -- 磁盘与网络 ------------------------------------------------------------------------------

def _io_at(c: Ctx, t: float) -> Tuple[float, float]:
    """t 时刻库的累计读写字节(env.os_runtime 同源);六个磁盘指标与相邻采样点共用,按世界缓存。"""
    return memo(c.st.model, ("plat-io", c.st.inst.name, t), lambda: env_host.db_io_bytes(c.st, t))


def _io_rate(c: Ctx) -> Tuple[float, float]:
    """一个采集周期里库的读写吞吐(字节/秒)。"""
    span = max(1.0, min(c.freq, 60.0))
    a, b = _io_at(c, c.x - span), _io_at(c, c.x)
    return max(0.0, (b[0] - a[0]) / span), max(0.0, (b[1] - a[1]) / span)


def read_mbps(c: Ctx) -> float:
    return _io_rate(c)[0] / MB + extra_load(c)[1]


def write_mbps(c: Ctx) -> float:
    return _io_rate(c)[1] / MB + extra_load(c)[2]


def _iops(c: Ctx) -> float:
    return read_mbps(c) * 1024.0 / READ_IO_KB + write_mbps(c) * 1024.0 / WRITE_IO_KB


def _ms_per(c: Ctx, base: float, per_mbps: float, mbps: float, tag: str) -> float:
    return noise.jitter(base + mbps * per_mbps, 0.08, "plat-lat", tag, c.host, math.floor(c.x / 10.0))


def _sql_rate(c: Ctx, key: str = "calls") -> float:
    if key == "calls":
        return sum(s.rate(c.x) for s in c.st.sqls)
    return sum(s.rate(c.x) * s.per_call(c.x, key) for s in c.st.sqls)


def _wal_rate(c: Ctx) -> float:
    return max(0.0, c.st.im.wal.rate.value(c.x))


def net_in_kbps(c: Ctx) -> float:
    if c.node.is_standby:
        return _wal_rate(c) / 1024.0 + _sql_rate(c) * REQ_KB
    return _sql_rate(c) * REQ_KB


def net_out_kbps(c: Ctx) -> float:
    rows = _sql_rate(c, "rows") * ROW_KB
    if c.node.is_standby:
        return rows
    standbys = sum(1 for n in c.st.model.doc.instances if n.is_standby)
    return rows + _wal_rate(c) * standbys / 1024.0


def _zero(c: Ctx) -> float:
    return 0.0


HOST_FNS: Dict[str, Callable[[Ctx], Optional[float]]] = {
    "sys001_cpu_usage": cpu_pct,
    "cpu_sys_usage": sys_pct,
    "cpu_user_usage": lambda c: max(0.0, cpu_pct(c) - sys_pct(c)),
    "sys002_idle_usage": lambda c: max(0.0, 100.0 - cpu_pct(c) - iowait_pct(c)),
    "sys016_cpu_load": _load,
    "cpu_wait_usage": iowait_pct,
    "sys010_mem_usage": lambda c: _host_mem(c)["used"] / _host_mem(c)["total"] * 100.0,
    "mem_used_size": lambda c: _host_mem(c)["used"] / GIB,
    "buffer_size": lambda c: BUFFER_BYTES / GIB,
    "cache_size": lambda c: _host_mem(c)["cache"] / GIB,
    "sys013_mem_free_size": lambda c: _host_mem(c)["free"] / GIB,
    "sys024_swap_total_size": _zero,
    "sys026_swap_used_size": _zero,
    "sys025_swap_used_ratio": _zero,
    "sys072_disk_read_throughput": read_mbps,
    "sys071_disk_write_throughput": write_mbps,
    "sys081_svctm": lambda c: _ms_per(c, 0.08, 0.0002, read_mbps(c) + write_mbps(c), "svctm"),
    "sys069_iops": _iops,
    "sys075_avg_disk_ms_per_write": lambda c: _ms_per(c, 0.32, 0.0004, write_mbps(c), "w"),
    "sys076_avg_disk_ms_per_read": lambda c: _ms_per(c, 0.55, 0.0009, read_mbps(c), "r"),
    "sys064_disk_total_size": lambda c: platform_disk.capacity_bytes(c.st) / GIB,
    "sys063_disk_used_size": lambda c: platform_disk.used_bytes(c.st, c.x) / GIB,
    "sys065_disk_usage": lambda c: platform_disk.usage_pct(c.st, c.x),
    "sys014_signal_num": _zero,
    "rds122_gaussv5_fd_leak_num": _zero,
    "sys041_sys_disk_usage": lambda c: SYS_DISK_PCT + noise.unit("plat-sysdisk", c.host) * 3.0,
    "sys023_file_handler_num": lambda c: noise.jitter(FILE_HANDLE_PCT, 0.1, "plat-fh", c.host, math.floor(c.x / 300)),
    "sys011_bytes_in": net_in_kbps,
    "sys012_bytes_out": net_out_kbps,
    "rx_errors": _zero, "rx_dropped": _zero, "tx_errors": _zero, "tx_dropped": _zero,
}
