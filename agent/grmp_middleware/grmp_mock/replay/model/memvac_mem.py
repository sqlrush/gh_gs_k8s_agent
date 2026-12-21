"""内存账(剧本 04-MEM 的硬规矩):实例级 gs_total_memory_detail、会话级 dbe_perf.session_memory 共用一本账。

  动态已用 = 共享内存上下文(memory.shared_ctx_mb)+ 此刻全部会话的内存之和(SessionView.mem_mb,含 autovacuum worker
             与 GRMP 自己这条连接);进程已用 = 动态已用 + 共享已用 + 其他已用(都取整到 MB 后相加,分项之和精确等于总数)。
  动态峰值 = max(本实例 memory.peak_mb 的历史最大(instances[].memory 可逐键覆盖全局 memory,本实例没写取全局),
             或「共享上下文 + memvac.memory.night_peak_session_mb」;此刻的动态已用;
             近 6 小时会话内存变化点上的动态已用),不超过 max_dynamic_mb,随时间单调不减。
  会话 sessid = 「会话建立时刻的 epoch 秒.线程号」(剧本 MEM 的例子已核对);used_mem = round(mem_mb)。
  执行部分:连接池会话在执行的那条 SQL 的 mem_mb、明确会话步骤写的 mem_mb 超出会话基线的部分;
            其余在执行的会话至少切 0.15–0.6 MB 给执行器(不超过会话内存的 30%)。
  会话峰值 peak_mem:连接池槽 = max(空闲内存 + 槽存活期内该连接池真有负载的 SQL 的最大单次 mem_mb + 抖动,
            批次 mem_mb 曲线在 [建立, t] 内的最大值);定时作业会话 = 最近一次运行的 Job.mem_mb(只由作业跑的
            SQL 不进连接池槽的峰值);明确会话 = 步骤 mem_mb 的最大值;人群 = 按人群 mem_mb 曲线的历史最大放大。
"""
from __future__ import annotations

import math
import weakref
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .. import noise, series
from ..clock import TZ
from ..series import Curve
from . import memvac_autovac as autovac
from . import pools
from .memvac_cfg import of as cfg_of
from .session_types import SessionView

MB = 1024 * 1024
_PEAK_LOOKBACK_S = 6 * 3600.0
_PEAK_KNOTS = 6

# gs_total_memory_detail 的 24 行(openGauss 源码 pv_total_memory_detail 的顺序;集中式没有的项为 0,待核实)
TYPES = ("max_process_memory", "process_used_memory", "max_dynamic_memory", "dynamic_used_memory",
         "dynamic_peak_memory", "dynamic_used_shrctx", "dynamic_peak_shrctx", "max_backend_memory",
         "backend_used_memory", "max_shared_memory", "shared_used_memory", "max_cstore_memory", "cstore_used_memory",
         "max_sctpcomm_memory", "sctpcomm_used_memory", "sctpcomm_peak_memory", "other_used_memory",
         "gpu_max_dynamic_memory", "gpu_dynamic_used_memory", "gpu_dynamic_peak_memory", "pooler_conn_memory",
         "pooler_freeconn_memory", "storage_compress_memory", "udf_reserved_memory")
# 与 realtime 家族(memory_node_detail)共用世界 memory 一节的同名键,同一行处处一致
_FIXED_KEYS = {"max_backend_memory": ("max_backend_mb", 2048), "backend_used_memory": ("backend_used_mb", 412),
               "max_cstore_memory": ("max_cstore_mb", 1024), "cstore_used_memory": ("cstore_used_mb", 37),
               "udf_reserved_memory": ("udf_reserved_mb", 200)}
_DEFAULTS = {"max_process_mb": 409600, "max_dynamic_mb": 262144, "max_shared_mb": 133120, "shared_used_mb": 132480,
             "shared_ctx_mb": 120000, "other_used_mb": 1130}


@dataclass(frozen=True)
class SessionMem:
    view: SessionView
    sessid: str
    sesstype: str
    mem_mb: float
    exec_mb: float
    init_mb: int
    used_mb: int
    peak_mb: int

    @property
    def total_bytes(self) -> int:
        return int(round(self.mem_mb * MB))

    @property
    def exec_bytes(self) -> int:
        return min(self.total_bytes, int(round(self.exec_mb * MB)))


# -- 会话 -----------------------------------------------------------------------------

def epoch(st, t: float) -> float:
    return st.local(t).replace(tzinfo=TZ).timestamp()


def sessid(st, v: SessionView) -> str:
    return "%d.%d" % (int(math.floor(epoch(st, v.backend_start))), v.pid)


def sesstype(v: SessionView) -> str:
    """后台线程写线程名(application_name),客户端会话写 postgres(待核实)。"""
    return v.app if v.kind == "background" else "postgres"


def _explicit(st, v: SessionView):
    sid = v.tags.get("id")
    return st.model.actors.explicit_by_id(str(sid)) if v.kind == "explicit" and sid else None


def _planned_mb(st, v: SessionView) -> float:
    """世界写明的执行内存:连接池会话在执行的 SQL 的 mem_mb;明确会话步骤 mem_mb 超出会话基线的部分。"""
    if not v.active or v.kind == "background":
        return 0.0
    if v.kind == "job" and "mem_base" in v.tags:          # 扩展 job_session_memory:超出常驻的部分都在执行里
        return max(0.0, v.mem_mb - float(v.tags["mem_base"]))
    if v.kind == "pool":
        sql = st.sql_by_id(v.sql_id)
        return min(v.mem_mb, sql.per_call(st.t, "mem_mb")) if sql else 0.0
    if v.kind == "explicit":
        exp = _explicit(st, v)
        return max(0.0, v.mem_mb - exp.mem_mb) if exp else 0.0
    return 0.0


def exec_mb(st, v: SessionView) -> float:
    """会话内存里「正在执行的语句」那部分。"""
    if not v.active or v.kind == "background":
        return 0.0
    planned = _planned_mb(st, v)
    if planned > 0:
        return min(planned, v.mem_mb)
    floor = 0.15 + 0.45 * noise.unit("exec-mb", v.pid, v.sql_id)
    return min(floor, 0.3 * v.mem_mb)


# -- 会话峰值 ---------------------------------------------------------------------------

def _loaded_peak(sql, since: float, t: float) -> float:
    """[since, t] 内这条 SQL 真有负载(rate > 0)的分段里,单次内存的最大值。"""
    vals = [float(seg.per_call.get("mem_mb", 0.0)) for seg in sql.segments
            if seg.rate > 0 and seg.t0 <= t and seg.t1 > since]
    return max(vals, default=0.0)


def _app_sql_peak(st, v: SessionView) -> float:
    """连接池槽存活期内,这个应用的连接池上真跑过的 SQL 单次内存的最大值。只由定时作业跑、load 里 rate 恒为 0 的
    SQL 不算:它的内存只记在作业会话上。"""
    sqls = st.model.workload.of_app(v.instance, v.app)
    return max((_loaded_peak(s, v.backend_start, st.t) for s in sqls), default=0.0)


def _cohort_of(st, v: SessionView) -> Optional[pools.Cohort]:
    """连接池槽所属的批次(槽的 key = pool:应用:批次:序号)。"""
    prefix = "pool:%s:" % v.app
    if not v.key.startswith(prefix):
        return None
    name = v.key[len(prefix):].rsplit(":", 1)[0]
    app = pools.find(st.model.apps, v.app)
    return next((c for c in app.cohorts if c.name == name), None) if app else None


def _pool_peak(st, v: SessionView) -> float:
    """max(空闲内存 + 存活期内最大的那条 SQL + 一点分配抖动,批次 mem_mb 曲线在 [建立, t] 内的最大值)。
    批次曲线按本槽的抖动比例放大,且不低于曲线本身。"""
    base = v.mem_mb - _planned_mb(st, v)
    extra = 0.4 + 8.6 * noise.unit("pool-peak", v.pid) ** 2
    now = base + _app_sql_peak(st, v) + extra
    c = _cohort_of(st, v)
    if c is None:
        return now
    hist = c.mem_mb.max_between(v.backend_start, st.t)
    cur = c.mem_mb.value(st.t)
    return max(now, hist, base * hist / cur if cur > 0 else hist)


def _job_peak(st, v: SessionView) -> float:
    """定时作业会话:本会话里跑过一次以上的,峰值取最近一次运行的 mem_mb(Job.mem_mb);还没跑过的按空闲内存兜底。"""
    job = next((j for j in st.model.actors.jobs if j.id == v.tags.get("job")), None)
    if job is None or job.every <= 0:
        return v.mem_mb * 1.3
    i = int(math.floor((min(st.t, job.until) - job.first) / job.every))
    start = job.first + i * job.every if i >= 0 else None
    if start is None or start < v.backend_start or start > st.t:
        return v.mem_mb * 1.3
    return max(v.mem_mb, job.mem_mb)


def _explicit_peak(st, v: SessionView) -> float:
    exp = _explicit(st, v)
    steps = [s.mem_peak(st.t) for s in (exp.steps if exp else ()) if s.mem_mb is not None and s.at <= st.t]
    return max([v.mem_mb] + steps + ([exp.mem_mb] if exp else []))


def _crowd_peak(st, v: SessionView) -> float:
    crowd = next((c for c in st.model.actors.crowds if c.id == v.tags.get("crowd")), None)
    if crowd is None or crowd.mem_mb.value(st.t) <= 0:
        return v.mem_mb
    return v.mem_mb * crowd.mem_mb.max_between(v.backend_start, st.t) / crowd.mem_mb.value(st.t)


def _peak_float(st, v: SessionView) -> float:
    if v.kind == "self":
        return 7.9
    if v.kind == "background":
        return v.mem_mb * (1.2 + 0.4 * noise.unit("bg-peak", v.pid))
    if v.kind == "job" and "job" in v.tags:
        return _job_peak(st, v)
    if v.kind == "job" and "mem_peak" in v.tags:          # 扩展 job_session_memory:本次运行以来曲线的最大值
        return max(v.mem_mb, float(v.tags["mem_peak"]))
    by_kind = {"pool": _pool_peak, "explicit": _explicit_peak, "crowd": _crowd_peak}
    fn = by_kind.get(v.kind)
    return fn(st, v) if fn else v.mem_mb * 1.3


def _init_mb(st, v: SessionView, used: int) -> int:
    lo, hi = cfg_of(st).init_mb
    return min(used, int(round(lo + (hi - lo) * noise.unit("init-mem", v.pid))))


def session_mem(st, v: SessionView) -> SessionMem:
    ex = exec_mb(st, v)
    used = int(round(v.mem_mb))
    peak = max(used, int(round(_peak_float(st, v))))
    return SessionMem(view=v, sessid=sessid(st, v), sesstype=sesstype(v), mem_mb=v.mem_mb, exec_mb=ex,
                      init_mb=_init_mb(st, v, used), used_mb=used, peak_mb=peak)


def session_mems(st) -> List[SessionMem]:
    """此刻全部会话的内存(一次调用内缓存)。"""
    cache = st.__dict__.setdefault("_memvac_cache", {})
    if "mems" not in cache:
        cache["mems"] = [session_mem(st, v) for v in st.sessions]
    return cache["mems"]


# -- 实例 ------------------------------------------------------------------------------

def instance_mem(st, key: str) -> float:
    """本实例的内存账一项(MB):instances[].memory 逐键叠在全局 memory 上,没写取默认值。平台的进程内存曲线也用它。"""
    return st.im.mem(key, _DEFAULTS[key])


def dynamic_used_mb(st, sessions_mb: Optional[float] = None) -> float:
    total = sum(s.mem_mb for s in session_mems(st)) if sessions_mb is None else sessions_mb
    return instance_mem(st, "shared_ctx_mb") + total


def _knots(st) -> List[float]:
    """近 6 小时会话内存可能变化的时刻(人群数量曲线的拐点、明确会话写了 mem_mb 的步骤、步骤执行内存曲线的拐点)。"""
    lo = max(st.instance_start, st.t - _PEAK_LOOKBACK_S)
    pts = set()
    for c in st.model.actors.crowds:
        pts.update(x for x in c.count.breakpoints() if lo <= x < st.t)
    for e in st.model.actors.explicit:
        pts.update(s.at + 1.0 for s in e.steps if s.mem_mb is not None and lo <= s.at + 1.0 < st.t)
        pts.update(x for s in e.steps if s.mem_curve is not None for x in s.mem_curve.breakpoints()
                   if lo <= x < st.t and s.at <= x and (s.end is None or x < s.end))
    return sorted(pts)[-_PEAK_KNOTS:]


_PEAK_CURVES: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _peak_curve(st) -> Optional[Curve]:
    """本实例的 memory.peak_mb(st.im.memory 是 instances[].memory 逐键覆盖全局 memory 之后的那份);
    本实例没有时退回全局 memvac_cfg.peak_curve。按实例缓存解析结果。"""
    raw = (getattr(st.im, "memory", None) or {}).get("peak_mb")
    if raw is None:
        return cfg_of(st).peak_curve
    hit = _PEAK_CURVES.get(st.im)
    if hit is None or hit[0] is not raw:
        hit = (raw, series.parse(raw, st.model.doc.question_clock))
        _PEAK_CURVES[st.im] = hit
    return hit[1]


def dynamic_peak_mb(st) -> float:
    cfg = cfg_of(st)
    curve = _peak_curve(st)
    if curve is not None:
        base = curve.max_between(st.instance_start, st.t)
    else:
        base = instance_mem(st, "shared_ctx_mb") + cfg.night_peak_session_mb
    past = [instance_mem(st, "shared_ctx_mb") + sum(v.mem_mb for v in st.sessions_at(x)) for x in _knots(st)]
    return min(instance_mem(st, "max_dynamic_mb"), max([base, dynamic_used_mb(st)] + past))


def detail_rows(st) -> List[Tuple[str, int]]:
    """gs_total_memory_detail 的 (memorytype, MB)。进程已用 = 动态已用 + 共享已用 + 其他已用(取整后相加)。"""
    dyn = int(round(dynamic_used_mb(st)))
    peak = max(dyn, int(round(dynamic_peak_mb(st))))
    shared_used, other = int(round(instance_mem(st, "shared_used_mb"))), int(round(instance_mem(st, "other_used_mb")))
    shrctx = int(round(instance_mem(st, "shared_ctx_mb")))
    vals: Dict[str, int] = {
        "max_process_memory": int(round(instance_mem(st, "max_process_mb"))),
        "process_used_memory": dyn + shared_used + other,
        "max_dynamic_memory": int(round(instance_mem(st, "max_dynamic_mb"))), "dynamic_used_memory": dyn,
        "dynamic_peak_memory": peak, "dynamic_used_shrctx": shrctx,
        "dynamic_peak_shrctx": min(peak, int(round(shrctx * 1.004))),
        "max_shared_memory": int(round(instance_mem(st, "max_shared_mb"))), "shared_used_memory": shared_used,
        "other_used_memory": other,
    }
    for name, (key, default) in _FIXED_KEYS.items():
        vals[name] = int(round(st.im.mem(key, default)))
    return [(name, vals.get(name, 0)) for name in TYPES]


def is_worker(v: SessionView) -> bool:
    return autovac.is_worker(v)
