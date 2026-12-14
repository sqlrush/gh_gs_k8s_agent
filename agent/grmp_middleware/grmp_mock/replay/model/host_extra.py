"""库外负荷:主机上数据库以外的进程占的 CPU 与读写(剧本 platform.metrics.host_extra,加派生的每晚自动备份)。

平台的主机曲线(model/platform_host_metrics)与库内的 dbe_perf.os_runtime(model/env_host)用同一份:
  - CPU:cpu_pct 是占整机的百分比(折成核数 = cpu_pct ÷ 100 × 核数),其中 3 成算系统态;
  - 读写:read_mbps / write_mbps(MB/s),os_runtime 的 VM_PAGE_IN / OUT_BYTES 按它积分,平台读写吞吐直接加;
  - IO 等待:每 MB/s 读写多 0.005 个百分点(待核实)。
都只影响主机,不进库内时间模型(会话、等待事件、SQL 耗时照旧)。负荷在各段内是常数,积分按分段精确求。
"""
from __future__ import annotations

from typing import List, Tuple

from . import platform_backup
from .platform_nodes import primary_name, spec

EXTRA_SYS_SHARE = 0.3
IOWAIT_PER_MBPS = 1.0 / 200.0


def load(st, node: str, t: float) -> Tuple[float, float, float]:
    """node 主机在 t 时刻的库外负荷 (CPU %, 读 MB/s, 写 MB/s)。"""
    cpu = read = write = 0.0
    for e in spec(st).host_extra:
        if e.node == node and e.on(t):
            cpu, read, write = cpu + e.cpu_pct, read + e.read_mbps, write + e.write_mbps
    bc, br, bw = platform_backup.host_load(st, node, t)
    return cpu + bc, read + br, write + bw


def breakpoints(st, node: str) -> List[float]:
    """负荷变化的时刻(剧本各段的起止、派生备份的起止)。"""
    pts = set()
    for e in spec(st).host_extra:
        if e.node == node:
            pts.add(e.t0)
            if e.t1 is not None:
                pts.add(e.t1)
    if node == primary_name(st):
        pts.update(platform_backup.load_breakpoints(st))
    return sorted(pts)


def integral(st, node: str, a: float, b: float) -> Tuple[float, float, float]:
    """[a, b] 内的积分:(CPU 百分比·秒, 读 MB, 写 MB)。"""
    if b <= a:
        return 0.0, 0.0, 0.0
    cuts = [a] + [x for x in breakpoints(st, node) if a < x < b] + [b]
    out = [0.0, 0.0, 0.0]
    for lo, hi in zip(cuts, cuts[1:]):
        vals = load(st, node, (lo + hi) / 2.0)
        for i in range(3):
            out[i] += vals[i] * (hi - lo)
    return out[0], out[1], out[2]


def iowait_pct(read_mbps: float, write_mbps: float) -> float:
    return (read_mbps + write_mbps) * IOWAIT_PER_MBPS
