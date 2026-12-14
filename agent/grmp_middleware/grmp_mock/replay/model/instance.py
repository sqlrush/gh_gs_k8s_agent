"""实例级指标:CPU、内存账、事务号、库级计数器、WAL 位置与复制、检查点 / 后台写、归档。

世界文件(统一环境给默认,本题按需覆盖):
  host:     {cores: 64, mem_bytes: 549755813888, cpu_pct: 曲线(可选,不写按负载推算), sys_share: 0.14,
             iowait_pct: 曲线, disk_util_pct: 曲线, bg_cores: 1.6}
  memory:   {max_process_mb, max_dynamic_mb, max_shared_mb, shared_used_mb, shared_ctx_mb, other_used_mb,
             peak_mb: 32739(可选,不写取历史最大)}
             某台与全局不同的写在 instances[].memory(如备库 {shared_ctx_mb: 9600, peak_mb: 13107}),逐键叠在全局 memory 上,
             写法同 instances[].params;st.im.memory / st.im.mem() 取的是叠好的那份,不写时与全局逐值一致
  counters: {xid_per_s, rollback_per_s, deadlocks_per_h, temp_files_per_h, temp_bytes_per_file, conflicts_per_h}
  replication: {wal_bytes_per_s: 曲线, primary_lsn_at_T: "47C/2D6E0A18",
                standbys: {dn_6002: {sent: 字节, write: 字节, flush: 字节, replay: 字节}},   # 各阶段落后主库的字节数,可写曲线
                slots: [{name, type, active, restart_lag_bytes 或 restart_lsn}], archive: {...}}
  bgwriter: {checkpoint_timeout_s, buffers_checkpoint_per_s, buffers_clean_per_s, buffers_backend_per_s, buffers_alloc_per_s}
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional

from .. import noise, series
from ..series import Curve
from ..world import WorldDoc, WorldError

MB = 1024.0 ** 2
WAL_SEG = 16 * MB


def parse_lsn(text: str) -> int:
    hi, lo = str(text).split("/")
    return (int(hi, 16) << 32) + int(lo, 16)


def format_lsn(value: float) -> str:
    v = int(value)
    return "%X/%X" % (v >> 32, v & 0xFFFFFFFF)


def wal_file(lsn: float, timeline: int = 1) -> str:
    v = int(lsn)
    seg = v // int(WAL_SEG)
    return "%08X%08X%08X" % (timeline, seg // 0x100, seg % 0x100)


@dataclass(frozen=True)
class Counter:
    """速率曲线的积分,带时间扭曲;origin 之前为 0。"""
    key: str
    rate: Curve
    origin: float
    phase: float
    base: float = 0.0

    def value(self, t: float) -> float:
        x = max(self.origin, noise.warp(self.key, t, self.phase))
        return self.base + self.rate.integral(self.origin, x)


def _curve(spec: Mapping[str, Any], key: str, default: Any, doc: WorldDoc) -> Curve:
    return series.parse(spec.get(key, default), doc.question_clock)


def instance_memory(doc: WorldDoc, name: str) -> Dict[str, Any]:
    """本实例的 memory 一节:全局 memory 逐键叠上 instances[].memory(按 name 找本实例那一项)。返回新 dict,不改世界。"""
    override: Mapping[str, Any] = {}
    for spec in doc.section("instances") or []:
        if isinstance(spec, Mapping) and spec.get("name") == name:
            override = spec.get("memory") or {}
    if not isinstance(override, Mapping):
        raise WorldError("实例 %s 的 memory 应是映射,实际是 %r" % (name, override))
    return {**(doc.section("memory") or {}), **override}


class InstanceModel:
    """一个实例(主库或某台备库)的实例级指标。备库的写入类计数器为 0,WAL 位置跟随主库减落后量。"""

    def __init__(self, doc: WorldDoc, name: str):
        self.doc = doc
        self.inst = doc.instance(name)
        self.host = doc.section("host") or {}
        self.memory = instance_memory(doc, name)
        cnt = doc.section("counters") or {}
        self.repl = doc.section("replication") or {}
        self.bgw = doc.section("bgwriter") or {}
        ph = doc.hour_phase
        start = doc.instance_start
        self.cores = int(self.host.get("cores", 64))
        self.xid = Counter("xid", _curve(cnt, "xid_per_s", 1800, doc), start, ph, float(cnt.get("xid_base", 9_870_000_000)))
        self.rollback = Counter("rb:" + name, _curve(cnt, "rollback_per_s", 0.05, doc), doc.stats_reset, ph)
        self.deadlocks = Counter("dl:" + name, _curve(cnt, "deadlocks_per_h", 0, doc).scaled(1 / 3600.0), doc.stats_reset, ph)
        self.temp_files = Counter("tf:" + name, _curve(cnt, "temp_files_per_h", 6, doc).scaled(1 / 3600.0), doc.stats_reset, ph)
        self.temp_bytes_per_file = float(cnt.get("temp_bytes_per_file", 48 * MB))
        self.conflicts = Counter("cf:" + name, _curve(cnt, "conflicts_per_h", 0, doc).scaled(1 / 3600.0), doc.stats_reset, ph)
        self.wal = Counter("wal", _curve(self.repl, "wal_bytes_per_s", 1.83 * MB, doc), start, ph)
        self._lsn0 = self._lsn_base()

    # -- WAL 与复制 -------------------------------------------------------------

    def _lsn_base(self) -> float:
        at_t = self.repl.get("primary_lsn_at_T")
        if at_t:
            return parse_lsn(at_t) - self.wal.value(0.0)
        return float(0x47C << 32) - self.wal.value(0.0) + 0x2D6E0A18

    def primary_lsn(self, t: float) -> float:
        return self._lsn0 + self.wal.value(t)

    def standby_lag(self, node: str, stage: str, t: float) -> float:
        """某台备库某个阶段(sent / write / flush / replay)落后主库的字节数。"""
        spec = (self.repl.get("standbys") or {}).get(node) or {}
        defaults = {"sent": 0, "write": 120_000, "flush": 240_000, "replay": 420_000}
        val = series.parse(spec.get(stage, defaults.get(stage, 0)), self.doc.question_clock).value(t)
        if val <= 0:
            return 0.0
        # 抖动的绝对量压在约 150 KB 以内:大落后量(GB 级)不能因为抖动让备库位置倒退
        return max(0.0, noise.jitter(val, min(0.25, 150_000.0 / val), "lag", node, stage, int(t)))

    def standby_lsn(self, node: str, stage: str, t: float) -> float:
        stages = ("sent", "write", "flush", "replay")
        lags = [self.standby_lag(node, s, t) for s in stages[: stages.index(stage) + 1]]
        return self.primary_lsn(t) - max(lags)

    # -- CPU 与内存 ---------------------------------------------------------------

    def cpu_busy_cores(self, t: float, sql_cpu_cores: float) -> float:
        """此刻在忙的核数:世界给了 cpu_pct 就按它,否则 = 库内 CPU 并发(sql_cpu_cores:State 传入 SQL 负载加人群 /
        明确会话 / 作业的 CPU 份额)+ 后台,封顶核数。"""
        if "cpu_pct" in self.host:
            pct = series.parse(self.host["cpu_pct"], self.doc.question_clock).value(t)
            return pct / 100.0 * self.cores
        bg = series.parse(self.host.get("bg_cores", 1.6), self.doc.question_clock).value(t)
        return min(self.cores, sql_cpu_cores + bg)

    def gauge(self, key: str, default: float, t: float) -> float:
        return series.parse(self.host.get(key, default), self.doc.question_clock).value(t)

    def mem(self, key: str, default: float) -> float:
        return float(self.memory.get(key, default))

    # -- 后台写与检查点 -------------------------------------------------------------

    def bg_counter(self, key: str, default_rate: float) -> Counter:
        rate = series.parse(self.bgw.get(key, default_rate), self.doc.question_clock)
        return Counter("bgw:%s:%s" % (self.inst.name, key), rate, self.doc.stats_reset, self.doc.hour_phase)

    def checkpoints_req(self, t: float) -> int:
        """请求触发的检查点次数(自统计重置):平时按天均匀的几次 + 剧本点名的时刻。各家族同源。"""
        origin = self.doc.stats_reset
        if t <= origin:
            return 0
        per_day = float(self.bgw.get("checkpoints_req_per_day", 0.0))
        base = int((t - origin) * per_day / 86400.0) if per_day > 0 else 0
        named = sum(1 for x in self.bgw.get("req_checkpoints") or [] if origin < self.doc.at(x) <= t)
        return base + named

    def checkpoints_timed(self, t: float) -> int:
        period = float(self.bgw.get("checkpoint_timeout_s", 900))
        return int(max(0.0, t - self.doc.stats_reset) // period)

    def bgwriter(self, t: float) -> Dict[str, float]:
        """pg_stat_bgwriter 一行(自统计重置)。写入类在备库上为 0(备库的检查点是重启点,另算,待核实)。
        世界 bgwriter 一节可给 checkpoints_req_per_day(平时按天均匀)、req_checkpoints(剧本点名的按需检查点时刻列表)、
        maxwritten_clean_per_h、checkpoint_write_ms、checkpoint_sync_ms。"""
        timed = self.checkpoints_timed(t)
        req = self.checkpoints_req(t)
        each_write = float(self.bgw.get("checkpoint_write_ms", float(self.bgw.get("checkpoint_timeout_s", 900)) * 500.0))
        each_sync = float(self.bgw.get("checkpoint_sync_ms", 1260.0))
        n = timed + req
        standby = self.inst.is_standby
        val = (lambda key, rate: 0.0 if standby else self.bg_counter(key, rate).value(t))
        return {"checkpoints_timed": float(timed), "checkpoints_req": float(req),
                "checkpoint_write_time": n * noise.jitter(each_write, 0.04, "ckw", self.inst.name),
                "checkpoint_sync_time": n * noise.jitter(each_sync, 0.1, "cks", self.inst.name),
                "buffers_checkpoint": val("buffers_checkpoint_per_s", 1830), "buffers_clean": val("buffers_clean_per_s", 310),
                "maxwritten_clean": self.bg_counter("maxwritten_clean_per_h", 2.0).value(t) / 3600.0,
                "buffers_backend": val("buffers_backend_per_s", 42), "buffers_backend_fsync": 0.0,
                "buffers_alloc": self.bg_counter("buffers_alloc_per_s", 2700).value(t), "stats_reset": self.doc.stats_reset}
