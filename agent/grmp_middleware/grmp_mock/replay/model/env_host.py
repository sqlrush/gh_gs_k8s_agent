"""主机运行态(dbe_perf.os_runtime):CPU 各类时间、内存、换页、负载。累计值自主机开机起算,只增不减。

数据来源:CPU 忙核数取 st.cpu_busy_cores(世界给了 host.cpu_pct 就按它,否则 = SQL 负载的 CPU 并发 + 人群 / 明确会话 /
作业的 CPU 份额 + 后台,与时间模型 CPU_TIME 同一口径),对时间积分:SQL 负载与后台按分段 Simpson,人群 / 会话 / 作业
按 aggregates.actor_cpu_seconds 精确积分(两者之和就是忙核数的积分);用户态 / 系统态按 host.sys_share 拆;
IO 等待按 host.iowait_pct;其余是空闲(各项之和 = 核数 × 开机时长)。
世界文件(host 一节,统一环境给默认,本题按需覆盖):
  host: {cores: 64, sockets: 2, cpu_cores: 64, mem_bytes: ..., sys_share: 0.14, iowait_pct: 1.8,
         nice_share: 0.002, boot: T-9d6h18m, load: 曲线(可选,不写按忙核数与会话推算)}
口径(openGauss 源码 os_run_info 读 /proc/stat、/proc/loadavg、/proc/vmstat,GaussDB 商用版待核实):
  - *_TIME 单位是百分之一秒,各 CPU 合计;AVG_*_TIME = 合计 / NUM_CPUS;
  - BUSY_TIME = 用户态 + nice + 系统态 + 硬软中断(USER/SYS/NICE 之外约 1.5% 记在中断上)(待核实);
  - VM_PAGE_IN_BYTES / VM_PAGE_OUT_BYTES 取 pgpgin / pgpgout(块设备读写),这里按库的物理读、WAL 与刷脏推算(待核实);
  - LOAD 是 1 分钟平均负载:在 CPU 上跑的与等 IO 的线程数,CPU 不够时加上排队的。
库外负荷(platform.metrics.host_extra 与派生的每晚自动备份,model/host_extra,与平台主机曲线同一份)记进主机运行态:
  BUSY / SYS 多出 cpu_pct ÷ 100 × 核数(其中 3 成算系统态),IOWAIT 按库外读写吞吐折算,换页字节加上库外读写,
  LOAD 加上库外占的核数;只影响主机,不进库内时间模型(会话、等待事件、SQL 耗时照旧)。
计数器过一层时间扭曲(与 SQL 计数器同一套 noise.warp),隔 10 秒取两次相减,忙闲比例有自然起伏;
扭曲幅度按本世界的峰值利用率(含库外负荷)收窄,保证空闲时间也只增不减。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, List, Sequence, Tuple

from .. import noise, series
from ..series import Curve
from . import aggregates, host_extra
from .platform_nodes import memo

CS = 100.0                   # /proc/stat 的计时单位:百分之一秒
IRQ_SHARE = 0.015
PAGE = 8192.0
MB = 1024.0 * 1024.0
WARP_AMPLITUDE = 0.08        # 与 noise.WARP_AMPLITUDE 一致
WARP_MARGIN = 0.9            # 收窄扭曲时再留一成余量,空闲时间严格只增不减


@dataclass(frozen=True)
class CpuTimes:
    busy: float
    user: float
    sys: float
    nice: float
    iowait: float
    idle: float


def host_curve(st, key: str, default) -> Curve:
    """host 一节的一条曲线(本实例所在主机;平台主机曲线与 os_runtime 共用)。"""
    return series.parse((st.im.host or {}).get(key, default), st.model.doc.question_clock)



def boot_time(st) -> float:
    raw = (st.im.host or {}).get("boot")
    if raw is not None:
        return min(st.model.doc.at(raw), st.instance_start)
    return st.instance_start - 180.0 - noise.unit("boot", st.inst.host) * 420.0


def _hour_marks(st, a: float, b: float) -> List[float]:
    """昼夜系数按整点分段(model/load.py 的 Diurnal):有 SQL 乘了它,整点也是拐点。"""
    if not any(getattr(sql, "diurnal", None) for sql in st.sqls):
        return []
    phase = st.model.doc.hour_phase
    k0, k1 = math.ceil((a - phase) / 3600.0), math.floor((b - phase) / 3600.0)
    return [phase + k * 3600.0 for k in range(k0, k1 + 1)]


def _breakpoints(st, a: float, b: float) -> List[float]:
    pts = {a, b, st.instance_start}
    for sql in st.sqls:
        pts.update(seg.t0 for seg in sql.segments)
        pts.update(seg.t1 for seg in sql.segments)
    pts.update(_hour_marks(st, a, b))
    for key in ("cpu_pct", "bg_cores", "sys_share", "iowait_pct"):
        if key in (st.im.host or {}):
            pts.update(host_curve(st, key, 0).breakpoints())
    return sorted(x for x in pts if a <= x <= b and math.isfinite(x))


def _given_pct(st) -> bool:
    return "cpu_pct" in (st.im.host or {})


def busy_cores(st, t: float) -> float:
    """t 时刻的忙核数(平台主机 CPU、LOAD 用):State.cpu_busy_cores,实例启动前为 0(世界给了 cpu_pct 除外)。"""
    return 0.0 if t < st.instance_start and not _given_pct(st) else st.cpu_busy_cores(t)


def _base_busy(st, t: float) -> float:
    """忙核数里 SQL 负载与后台那部分(分段 Simpson 积分用;人群 / 会话 / 作业的那部分另按区间精确积分)。"""
    if t < st.instance_start and not _given_pct(st):
        return 0.0
    return st.im.cpu_busy_cores(t, st.sql_cpu_cores(t))


def _actor_seconds(st, a: float, b: float) -> float:
    """[a, b] 内人群、明确会话、作业在 CPU 上的秒数;世界给了 cpu_pct 时整条忙核数按它,不另加。"""
    lo = max(a, st.instance_start)
    return 0.0 if _given_pct(st) or b <= lo else st.actor_cpu_seconds(lo, b)


def _iowait_cores(st, t: float) -> float:
    return host_curve(st, "iowait_pct", 1.8).value(t) / 100.0 * st.im.cores


def _integrate(st, fn, a: float, b: float) -> float:
    """分段 Simpson:分段点取各曲线与 SQL 负载的拐点,段内各量是常数或线性,乘积也精确。"""
    total = 0.0
    pts = _breakpoints(st, a, b)
    for lo, hi in zip(pts, pts[1:]):
        if hi - lo <= 1e-9:
            continue
        eps = min(1e-6, (hi - lo) / 4.0)
        mid = (lo + hi) / 2.0
        total += (hi - lo) / 6.0 * (fn(lo + eps) + 4.0 * fn(mid) + fn(hi - eps))
    return total


# -- 库外负荷 ----------------------------------------------------------------------------

@dataclass(frozen=True)
class Extra:
    """库外负荷在一段时间里的积分:CPU 与 IO 等待折成核·秒,读写折成字节。"""
    cpu_core_s: float
    iowait_core_s: float
    read_bytes: float
    write_bytes: float


def _node(st) -> str:
    return st.inst.node_name


def extra_cores(st, t: float) -> Tuple[float, float]:
    """t 时刻库外负荷占的 (CPU 核数, IO 等待核数)。"""
    cpu, read, write = host_extra.load(st, _node(st), t)
    cores = st.im.cores
    return cpu / 100.0 * cores, host_extra.iowait_pct(read, write) / 100.0 * cores


def extra_between(st, a: float, b: float) -> Extra:
    cpu_pct_s, read_mb, write_mb = host_extra.integral(st, _node(st), a, b)
    cores = st.im.cores
    return Extra(cpu_core_s=cpu_pct_s / 100.0 * cores,
                 iowait_core_s=host_extra.iowait_pct(read_mb, write_mb) / 100.0 * cores,
                 read_bytes=read_mb * MB, write_bytes=write_mb * MB)


def _peak_util(st) -> float:
    """本世界(开机到 T 之后 30 天)忙核数 + IO 等待占核数(含库外负荷)的峰值,用来收窄扭曲幅度。人群 / 会话 / 作业
    的 CPU 按上界(aggregates.actor_cpu_peak)整段加上:只会高估峰值、扭曲得更保守,空闲时间照样只增不减。按世界缓存。"""
    def calc() -> float:
        a, b = boot_time(st), 30 * 86400.0
        pts = sorted(set(_breakpoints(st, a, b)) | {x for x in host_extra.breakpoints(st, _node(st)) if a <= x <= b})
        bound = 0.0 if _given_pct(st) else aggregates.actor_cpu_peak(st.model.actors, st.inst.name)
        vals = [_base_busy(st, x + 1e-6) + bound + _iowait_cores(st, x + 1e-6) + sum(extra_cores(st, x + 1e-6))
                for x in pts]
        return min(0.999, max(vals or [0.0]) / max(1, st.im.cores))
    return memo(st.model, ("os-peak", st.inst.name), calc)


def _warped(st, t: float) -> float:
    u = _peak_util(st)
    lam = 1.0 if u <= 0 else min(1.0, WARP_MARGIN * (1.0 - u) / (WARP_AMPLITUDE * u))
    w = noise.warp("os:%s" % st.inst.host, t, st.model.doc.hour_phase)
    return t + lam * (w - t)


def cpu_times(st, t: float) -> CpuTimes:
    """自开机到 t 的各类 CPU 时间(百分之一秒,全部 CPU 合计)。"""
    boot = boot_time(st)
    tw = max(boot, _warped(st, t))
    nice_share = float((st.im.host or {}).get("nice_share", 0.002))
    share = host_curve(st, "sys_share", 0.14)
    ex = extra_between(st, boot, tw)
    actor_s = _actor_seconds(st, boot, tw)
    busy_s = _integrate(st, lambda x: _base_busy(st, x), boot, tw) + actor_s + ex.cpu_core_s
    sys_s = _integrate(st, lambda x: _base_busy(st, x) * share.value(x), boot, tw) + \
        actor_s * share.value(0.0) + ex.cpu_core_s * host_extra.EXTRA_SYS_SHARE
    io_s = _integrate(st, lambda x: _iowait_cores(st, x), boot, tw) + ex.iowait_core_s
    sys_s = min(sys_s, busy_s * (1.0 - IRQ_SHARE - nice_share))
    nice_s = busy_s * nice_share
    user_s = max(0.0, busy_s * (1.0 - IRQ_SHARE) - sys_s - nice_s)
    total = st.im.cores * (t - boot)
    idle_s = max(0.0, total - busy_s - io_s)
    return CpuTimes(*(x * CS for x in (busy_s, user_s, sys_s, nice_s, io_s, idle_s)))


def db_io_bytes(st, t: float) -> Tuple[float, float]:
    """(page in, page out) 字节:库的物理读、WAL、刷脏推算,再加系统自身的少量读写(不含库外负荷;
    平台的读写吞吐在它的增量上另加库外读写)。"""
    up = max(0.0, t - boot_time(st))
    reads = st.db_cum("blks_read", None, t) * PAGE * 0.62
    wal = max(0.0, st.im.wal.value(t))
    flushed = sum(st.im.bg_counter(k, d).value(t) for k, d in (("buffers_checkpoint_per_s", 1830),
                                                               ("buffers_clean_per_s", 310),
                                                               ("buffers_backend_per_s", 42))) * PAGE
    return reads + up * 1.4 * MB, wal + flushed + up * 0.8 * MB



def host_io_bytes(st, t: float) -> Tuple[float, float]:
    """主机自开机的 (page in, page out) 字节:库的读写加库外读写(os_runtime 的 VM_PAGE_IN / OUT_BYTES)。"""
    pin, pout = db_io_bytes(st, t)
    ex = extra_between(st, boot_time(st), t)
    return pin + ex.read_bytes, pout + ex.write_bytes


def load_avg(st, t: float, sessions: Sequence) -> float:
    host = st.im.host or {}
    jit = noise.jitter(1.0, 0.04, "load", st.inst.host, math.floor(t / 5.0))
    if "load" in host:
        return max(0.0, host_curve(st, "load", 0).value(t) * jit)
    on_cpu = sum(1 for v in sessions if v.active and v.wait.on_cpu)
    on_io = sum(1 for v in sessions if v.active and v.wait.event_type == "IO_EVENT")
    queued = max(0, on_cpu - st.im.cores)
    return max(0.05, (busy_cores(st, t) + extra_cores(st, t)[0]) * jit + on_io * 0.6 + queued)


def os_runtime(st, t: float, sessions: Sequence) -> Dict[str, float]:
    """dbe_perf.os_runtime 的全部行(名字 → 值)。"""
    host = st.im.host or {}
    cores = st.im.cores
    c = cpu_times(st, t)
    pin, pout = host_io_bytes(st, t)
    out = {"NUM_CPUS": cores, "NUM_CPU_CORES": int(host.get("cpu_cores", cores)),
           "NUM_CPU_SOCKETS": int(host.get("sockets", 2)), "PHYSICAL_MEMORY_BYTES": int(host.get("mem_bytes", 549755813888)),
           "VM_PAGE_IN_BYTES": int(pin), "VM_PAGE_OUT_BYTES": int(pout), "LOAD": load_avg(st, t, sessions)}
    for name, val in (("BUSY", c.busy), ("USER", c.user), ("SYS", c.sys), ("NICE", c.nice), ("IOWAIT", c.iowait),
                      ("IDLE", c.idle)):
        out["%s_TIME" % name] = int(val)
        out["AVG_%s_TIME" % name] = int(val / cores)
    return out
