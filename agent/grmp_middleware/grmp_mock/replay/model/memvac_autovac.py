"""自动清理 worker 会话:按世界推出「此刻哪些 autovacuum worker 在清哪张表」,登记进 state.SESSION_SOURCES,
让 pg_stat_activity、pg_locks、gs_asp、内存、xmin 各处看到的是同一批 worker。

worker 的来源(世界小节写法见 memvac_cfg):
  1. memvac.autovacuum.workers:剧本点名的 worker(如防回卷清理),end 不写表示还在跑。
  2. 用户表 stats.last_autovacuum 的每个结束时刻(首条之前按 tablestats.event_at 同样「每天一次」往前推):
     本轮开始 = 结束 − round_s 里给这张表的时长,没给按 (表本体 + 索引) / speed_mb_s;与指定 worker 时段重叠的轮次让位;
     紧跟着(10 分钟内)有 last_autoanalyze 的,同一个 worker 接着做分析(VACUUM ANALYZE),到分析时刻结束;
     单独的 last_autoanalyze 是一次只分析的 worker(几秒到几十秒)。
  3. memvac.autovacuum.sweep:系统表上周期性的小清理(统一环境里「偶尔有 1 个 worker」)。
备库不跑 autovacuum;autovacuum=off 时只剩防回卷的 worker(PostgreSQL 语义,待核实)。
同一时刻最多 autovacuum_max_workers 个:按「指定的 → 由统计倒推的 → 系统表小清理」的先后取,多出来的等下一次。

会话形态:kind=background(没有客户端端口,client_port = -1)、application_name = AutoVacWorker、
query = 'autovacuum: VACUUM ANALYZE schema.表'(防回卷的加 ' (to prevent wraparound)',按 PG 9.2 的写法,待核实),
在事务里(xact_start = 本轮开始),持有该表的 ShareUpdateExclusiveLock。tags 里有 autovac(表名)与 wraparound。
"""
from __future__ import annotations

import math
import weakref
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .. import noise
from ..state import SESSION_SOURCES
from . import tablestats
from .catalog import Table
from .memvac_cfg import MemvacCfg, SweepSpec, of_model
from .session_types import CPU, LockReq, SessionView, lw_thread_id, thread_id, wait_for_event

APP = "AutoVacWorker"
LOCK_MODE = "ShareUpdateExclusiveLock"
_ANALYZE_GAP_S = 600.0
_DAY = 86400.0
_DAILY = ("last_autovacuum", "last_autoanalyze")
_MB = 1024.0 * 1024.0


@dataclass(frozen=True)
class Run:
    table: str
    db: str
    start: float
    end: Optional[float]
    vacuum: bool
    analyze: bool
    wraparound: bool
    mem_mb: Optional[float]
    pid: Optional[int]
    source: str

    def alive(self, t: float) -> bool:
        return self.start <= t and (self.end is None or t < self.end)

    @property
    def query(self) -> str:
        if self.vacuum:
            head = "autovacuum: VACUUM ANALYZE" if self.analyze else "autovacuum: VACUUM"
        else:
            head = "autovacuum: ANALYZE"
        tail = " (to prevent wraparound)" if self.wraparound else ""
        return "%s %s%s" % (head, self.table, tail)


# -- 指定的 worker(个数少,编译一次) ----------------------------------------------------------

_WORLD: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def world_runs(model) -> Tuple[Run, ...]:
    runs = _WORLD.get(model)
    if runs is None:
        runs = tuple(Run(w.table, w.db, w.start, w.end, True, w.analyze, w.wraparound, w.mem_mb, w.pid, "world")
                     for w in of_model(model).workers)
        _WORLD[model] = runs
    return runs


# -- 由表统计倒推的 worker(按 t 现算,与 tablestats.event_at 同一串时刻) ----------------------------

_DUR: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _cached(model, key: tuple, compute) -> float:
    """时长按 (表, 时刻) 缓存:同一轮在每个 t 上算出来的开始时刻必须一致,也省得每次重算表大小。"""
    memo = _DUR.setdefault(model, {})
    if key not in memo:
        memo[key] = compute()
    return memo[key]


def _vacuum_seconds(model, table: Table, at: float, cfg: MemvacCfg) -> float:
    given = cfg.round_s.get(table.qualified.lower())
    if given is not None:
        return given
    return _cached(model, ("v", table.qualified, at, cfg.speed_mb_s),
                   lambda: max(5.0, (table.heap_bytes(at) + table.index_bytes(at)) / _MB / cfg.speed_mb_s))


def _analyze_seconds(table: Table, at: float) -> float:
    return 6.0 + 30.0 * noise.unit("av-analyze", table.qualified, round(at, 3))


def _next_event(kind: str, times: Tuple[float, ...], t: float, created: Optional[float]) -> Optional[float]:
    """t 及以后最近的一次事件:列出的时刻,或首条之前「同一钟点每天一次」往前推的时刻(同 tablestats.event_at)。"""
    if times and t < times[0] and kind in _DAILY:
        x = times[0] - math.floor((times[0] - t) / _DAY) * _DAY
        return None if created is not None and x < created else x
    later = [x for x in times if x >= t]
    return later[0] if later else None


def _vacuum_run(model, table: Table, ev, e: float, cfg: MemvacCfg) -> Run:
    """以 e 结束清理的那一轮;10 分钟内紧跟着自动收集的,同一个 worker 做到收集结束。"""
    follow = _next_event("last_autoanalyze", ev.get("last_autoanalyze", ()), e, table.created)
    paired = follow is not None and follow - e <= _ANALYZE_GAP_S
    start = e - _vacuum_seconds(model, table, e, cfg)
    return Run(table.qualified, table.db, start, follow if paired else e, True, paired, False, None, None, "stats")


def _analyze_run(table: Table, vac: Tuple[float, ...], a: Optional[float], t: float) -> Optional[Run]:
    """单独的一次自动收集(前 10 分钟内有自动清理的,算清理那一轮顺带做的)。"""
    if a is None:
        return None
    prev_vac = tablestats.event_at("last_autovacuum", vac, a, table.created)
    if prev_vac is not None and a - prev_vac <= _ANALYZE_GAP_S:
        return None
    run = Run(table.qualified, table.db, a - _analyze_seconds(table, a), a, False, True, False, None, None, "stats")
    return run if run.alive(t) else None


def _table_run_at(model, table: Table, ev, cfg: MemvacCfg, t: float) -> Optional[Run]:
    vac = ev.get("last_autovacuum", ())
    for e in (tablestats.event_at("last_autovacuum", vac, t, table.created),
              _next_event("last_autovacuum", vac, t, table.created)):
        if e is not None:
            run = _vacuum_run(model, table, ev, e, cfg)
            if run.alive(t):
                return run
    a = _next_event("last_autoanalyze", ev.get("last_autoanalyze", ()), t, table.created)
    return _analyze_run(table, vac, a, t)


def _overlaps_named(run: Run, workers) -> bool:
    """同一张表上指定的 worker 与这一轮时段重叠:让位给指定的(一张表同一时刻只会有一个 worker)。"""
    r_end = math.inf if run.end is None else run.end
    for w in workers:
        w_end = math.inf if w.end is None else w.end
        if w.table.lower() == run.table.lower() and w.start < r_end and run.start < w_end:
            return True
    return False


def _stats_runs_at(model, cfg: MemvacCfg, t: float) -> List[Run]:
    if not cfg.from_stats:
        return []
    out = []
    for table in model.catalog.tables:
        spec = model.table_stats.get(table.qualified)
        if spec is None or not any(spec.events.get(k) for k in _DAILY):
            continue
        run = _table_run_at(model, table, spec.events, cfg, t)
        if run is not None and not _overlaps_named(run, cfg.workers):
            out.append(run)
    return out


# -- 周期性的系统表清理(按序号直接算,不展开) -------------------------------------------------

def _sweep_run(s: SweepSpec, origin: float, k: int) -> Run:
    start = origin + s.phase + k * s.period + 0.2 * s.period * noise.unit("sweep", s.table, k)
    dur = s.duration * (0.7 + 0.6 * noise.unit("sweep-dur", s.table, k))
    return Run(s.table, s.db, start, start + dur, True, False, False, None, None, "sweep")


def _sweep_runs_at(cfg: MemvacCfg, origin: float, t: float) -> List[Run]:
    out = []
    for s in cfg.sweep:
        k = int(math.floor((t - origin - s.phase) / s.period))
        for i in (k - 1, k):
            if i >= 0:
                r = _sweep_run(s, origin, i)
                if r.alive(t):
                    out.append(r)
    return out


# -- 此刻在跑的 worker ---------------------------------------------------------------

def _enabled(model, t: float) -> bool:
    return str(model.identity.param("autovacuum", t, "on")).lower() in ("on", "true", "1", "yes")


def runs_at(model, instance: str, t: float) -> List[Run]:
    """某实例某时刻在跑的 worker(主库才有)。"""
    inst = model.doc.instance(instance)
    if inst.is_standby or t < model.doc.instance_start:
        return []
    cfg = of_model(model)
    on = _enabled(model, t)
    out = [r for r in world_runs(model) if r.alive(t) and (on or r.wraparound)]
    if on:
        out += _stats_runs_at(model, cfg, t)
        named = {r.table.lower() for r in out}
        out += [r for r in _sweep_runs_at(cfg, model.doc.instance_start, t) if r.table.lower() not in named]
    return out[:max(len([r for r in out if r.source == "world"]), _max_workers(model, t))]


def _max_workers(model, t: float) -> int:
    """autovacuum_max_workers:worker 全忙时,排在后面的(系统表上的周期小清理)等下一次。"""
    try:
        return max(1, int(str(model.identity.param("autovacuum_max_workers", t, "3"))))
    except ValueError:
        return 3


def worker_pid(instance: str, run: Run) -> int:
    return run.pid if run.pid is not None else thread_id("autovac", instance, run.table, round(run.start, 3))


def _wait(run: Run, t: float):
    u = noise.unit("av-wait", run.table, round(run.start, 3), math.floor(t))
    if not run.vacuum:
        return wait_for_event("DataFileRead") if u < 0.5 else CPU
    if u < 0.55:
        return wait_for_event("DataFileRead")
    if u < 0.65:
        return wait_for_event("DataFileWrite")
    return CPU


def _mem(run: Run) -> float:
    if run.mem_mb is not None:
        return run.mem_mb
    return noise.jitter(11.5 if run.vacuum else 7.5, 0.25, "av-mem", run.table, round(run.start, 3))


def view_of(model, instance: str, run: Run, t: float) -> SessionView:
    pid = worker_pid(instance, run)
    return SessionView(key="autovac:%s:%.3f" % (run.table, run.start), kind="background", instance=instance, pid=pid,
                       lwtid=lw_thread_id("autovac", instance, run.table, round(run.start, 3)), app=APP,
                       user=str(model.doc.raw.get("initial_user", "rdsAdmin")), db=run.db, client_addr="",
                       client_port=-1, backend_start=run.start, state="active", query=run.query, sql_id=0,
                       query_start=run.start, state_change=run.start, xact_start=run.start, wait=_wait(run, t),
                       held=(LockReq("relation", LOCK_MODE, relation=run.table, since=run.start),), xid=None,
                       mem_mb=_mem(run), tags={"autovac": run.table, "wraparound": run.wraparound})


def autovac_sessions(model, instance: str, t: float) -> List[SessionView]:
    return [view_of(model, instance, r, t) for r in runs_at(model, instance, t)]


def is_worker(v: SessionView) -> bool:
    return "autovac" in v.tags


if autovac_sessions not in SESSION_SOURCES:
    SESSION_SOURCES.append(autovac_sessions)
