"""gs_asp(落表的活跃会话采样)的回放:每个样本时刻有几行、锁等待明细、涉及会话的末次样本。

口径(00-总览「监控数据的留存」,11-待核实 L1 / C6):
- 样本只落在 st.asp_times 给的时刻上;只采活跃会话:事务内空闲、空闲的不进,常驻后台线程不进,采集会话自己不进。
- 每个样本时刻的行数 = 那一刻非后台的活跃会话数(人群、明确会话、定时作业、连接池,加上家族模块经
  state.SESSION_SOURCES 补的活跃前台会话,如库内作业 JobWorker)。asp_counts 是全库唯一口径(diag.asp_app_series、env.obs_coverage
  直接 import),走快路径(不枚举空闲连接、不构造普通业务会话),与 st.active_sessions_at(t) 去掉后台线程后的条数
  逐一相等(单测核对)。签名 asp_counts(st, t) -> {应用名: 行数} 不要改。
- block_sessionid 按锁管理器算:持锁者不论活跃与否都在锁图里(事务内空闲的根会话照样挡人,只是自己不进样本)。
  锁图一律用核心 st.lock_graph_at(t)(不在事务里的空闲连接不进图、按时刻缓存),只在有等锁者的样本时刻调。
- event:等锁为锁类型,轻量锁 / IO 为事件名,STATUS 类为状态名,在 CPU 上为空(待核实)。
- 涉及会话的末次样本(hist_sessions):按会话来源分别判断哪些样本时刻采到了它 —— 明确会话 / 定时作业逐个时刻看,
  人群成员看人数曲线,连接池的槽按每个时刻被挑中的活跃槽反查(不逐槽扫描),2 天 1.7 万个样本也在秒级内。
"""
from __future__ import annotations

import weakref
from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .. import state as state_mod
from . import pools
from .actors import Crowd, Explicit, Job
from .realtime_locks import memo
from .session_types import LockReq, SessionView, thread_id

EPS = pools.EPS


# -- 每个样本时刻的行数 ---------------------------------------------------------------

def _cohort(app: pools.App, name: str) -> Optional[pools.Cohort]:
    name = name or app.cohorts[0].name
    return next((c for c in app.cohorts if c.name == name), None)


def _pool_of(st, crowd: Crowd) -> Tuple[Optional[pools.App], str]:
    app_name, _, cohort = crowd.on_pool.partition("/")
    app = pools.find(st.model.apps, app_name)
    return app, (cohort or (app.cohorts[0].name if app else ""))


def crowd_size(st, crowd: Crowd, t: float) -> int:
    """人群此刻实际有几个成员(借连接池的,受该批次连接数封顶)。"""
    n = int(crowd.count.value(t) + EPS)
    if n <= 0 or not crowd.on_pool:
        return max(0, n)
    app, cohort = _pool_of(st, crowd)
    c = _cohort(app, cohort) if app else None
    return min(n, int(c.count.value(t) + EPS)) if c else 0


def _crowd_app(st, crowd: Crowd) -> str:
    app = _pool_of(st, crowd)[0] if crowd.on_pool else None
    return app.name if app is not None else crowd.app


def pool_taken(st, app: pools.App, t: float) -> Dict[str, int]:
    """连接池各批次被人群占去的前几个槽(批次名 → 个数),与 Activity 的 taken 一致。"""
    out: Dict[str, int] = {}
    for crowd in st.model.actors.crowds:
        if crowd.instance != st.inst.name or not crowd.on_pool:
            continue
        papp, cohort = _pool_of(st, crowd)
        if papp is not None and papp.name == app.name:
            out[cohort] = max(out.get(cohort, 0), crowd_size(st, crowd, t))
    return out


def _has_load(st, app: pools.App) -> bool:
    """这个连接池有没有带负载的 SQL(一次调用内按应用缓存,不随样本时刻变)。"""
    return memo(st, "has_load:%s:%s" % (app.instance, app.name),
                lambda: any(s.segments for s in st.model.workload.of_app(app.instance, app.name)))


def business_count(st, app: pools.App, t: float, taken: Mapping[str, int]) -> int:
    if not _has_load(st, app):
        return 0
    free = app.conns(t) - sum(taken.values())
    return min(max(0, free), st.model.activity.business_active(app, t))


def job_running(job: Job, t: float) -> bool:
    """与 Activity 判断定时作业「此刻在跑」的口径相同。"""
    return job_pid(job, t) is not None


def job_pid(job: Job, t: float) -> Optional[int]:
    """t 时刻正在跑的那一次所在会话的线程号(connect: per_run 的作业每次运行是新线程);没在跑给 None。"""
    if t < job.backend_start:
        return None
    return next((job.pid_of(i) for i, s, e in job.runs_between(t - job.every * 2, t) if s <= t < e), None)


def _explicit_active(st, exp: Explicit, t: float) -> Optional[SessionView]:
    if t < exp.backend_start or (exp.end is not None and t >= exp.end):
        return None
    v = st.model.activity.explicit_view(exp, t)
    return v if v is not None and v.active else None


def _actor_counts(st, t: float):
    """(应用名, 活跃数) 逐个给出:人群、明确会话、作业、连接池业务会话。"""
    inst, actors = st.inst.name, st.model.actors
    for crowd in actors.crowds:
        if crowd.instance == inst and crowd.state == "active":
            yield _crowd_app(st, crowd), crowd_size(st, crowd, t)
    for exp in actors.explicit:
        if exp.instance == inst and _explicit_active(st, exp, t) is not None:
            yield exp.app, 1
    for job in actors.jobs:
        if job.instance == inst and job_running(job, t):
            yield job.app, 1
    for app in st.model.apps:
        if app.instance == inst:
            yield app.name, business_count(st, app, t, pool_taken(st, app, t))
    for v in extra_active(st, t):
        yield v.app, 1


def extra_active(st, t: float) -> List[SessionView]:
    """家族模块经 state.SESSION_SOURCES 补的会话里,此刻活跃的前台会话(如库内作业 JobWorker;
    autovacuum worker 是后台线程,不进 gs_asp)。判定与 st.active_sessions_at 一致。"""
    return [v for v in state_mod._extra_sessions(st.model, st.inst.name, t)       # noqa: SLF001 —— 核心给的补会话入口
            if v.active and v.kind != "background"]


def asp_counts(st, t: float) -> Dict[str, int]:
    """样本时刻 t 的 gs_asp 行数,按应用名分(不含后台线程与采集会话)。"""
    out: Counter = Counter()
    for app, n in _actor_counts(st, t):
        if n:
            out[app] += n
    return dict(out)


def asp_total(st, times: Iterable[float]) -> int:
    return sum(sum(asp_counts(st, t).values()) for t in times)


# -- 锁等待明细 ----------------------------------------------------------------------

@dataclass(frozen=True)
class AspRow:
    """一个样本里的一行(只为锁等待会话构造)。"""
    t: float
    view: SessionView
    lock: LockReq
    blocker: SessionView


def asp_event(view: SessionView) -> Optional[str]:
    if view.lock_wait is not None:
        return view.lock_wait.locktype
    w = view.wait
    if w.event not in ("", "none"):
        return w.event
    return w.status if w.status not in ("", "none") else None


def _lock_crowds(st) -> List[Crowd]:
    return [c for c in st.model.actors.crowds if c.instance == st.inst.name and c.state == "active"
            and isinstance(c.wait.get("lock"), dict)]


def _lock_explicit(st) -> List[Explicit]:
    """可能在等锁的明确会话:有步骤写了锁等待,或在接力等锁(relays)里。"""
    relayed = {sid for r in getattr(st.model.actors, "relays", ()) for sid in r.sessions}
    return [e for e in st.model.actors.explicit if e.instance == st.inst.name
            and (e.id in relayed or any(isinstance(s.wait, dict) and isinstance(s.wait.get("lock"), dict) for s in e.steps))]


def has_waiters(st, t: float) -> bool:
    if any(crowd_size(st, c, t) > 0 for c in _lock_crowds(st)):
        return True
    return any((v := _explicit_active(st, e, t)) is not None and v.lock_wait is not None for e in _lock_explicit(st))


# 锁图在模型上按 (实例, t) 缓存、跨调用共用;同一张图算出的等锁样本行也跟着图缓存(图不可变,结果不变)
_PAIRS_BY_GRAPH: "weakref.WeakKeyDictionary[Any, Tuple[AspRow, ...]]" = weakref.WeakKeyDictionary()


def pair_rows_at(st, t: float) -> List[AspRow]:
    graph = st.lock_graph_at(t)                  # 核心锁图;只在有等锁者的样本时刻调
    cached = _PAIRS_BY_GRAPH.get(graph)
    if cached is None:
        cached = tuple(_pairs_of(graph, t))
        _PAIRS_BY_GRAPH[graph] = cached
    return list(cached)


def _pairs_of(graph, t: float) -> List[AspRow]:
    out = []
    for w in graph.waiting():
        v = w.session
        if not v.active or v.kind == "background":
            continue
        b = graph.blocker(w)
        if b is not None and b.session.sessionid != v.sessionid:
            out.append(AspRow(t, v, w.lock, b.session))
    return out


def pair_rows(st, times: Sequence[float]) -> List[AspRow]:
    return [r for t in times if has_waiters(st, t) for r in pair_rows_at(st, t)]


# -- 涉及会话的末次样本 ----------------------------------------------------------------

_ACTOR_KINDS = frozenset({"explicit", "job", "crowd", "pool"})     # 会话 key 的前缀;其余是 SESSION_SOURCES 补的


@dataclass(frozen=True)
class SessionSamples:
    view: SessionView           # 末次样本那一刻的样子
    last: float
    samples: int


class SessionScan:
    """在给定的样本时刻里找某些会话被采到的时刻。"""

    def __init__(self, st, times: Sequence[float]):
        self.st = st
        self.times = list(times)
        self._active: Dict[float, List[SessionView]] = {}

    def report(self, views: Iterable[SessionView]) -> List[SessionSamples]:
        hits: Dict[Tuple[str, int], List[float]] = {}
        by_kind: Dict[str, List[SessionView]] = {}
        for v in views:
            by_kind.setdefault(v.key.split(":", 1)[0], []).append(v)
        for v in by_kind.get("explicit", []) + by_kind.get("job", []) + by_kind.get("crowd", []):
            hits[(v.key, v.pid)] = self._single(v)
        hits.update(self._pool(by_kind.get("pool", [])))
        extra = [v for kind, vs in by_kind.items() if kind not in _ACTOR_KINDS for v in vs]
        hits.update(self._extra(extra))
        out = []
        for (key, pid), ts in hits.items():
            if ts:
                view = self._view_at(key, pid, ts[-1])
                if view is not None:
                    out.append(SessionSamples(view, ts[-1], len(ts)))
        return out

    def _view_at(self, key: str, pid: int, t: float) -> Optional[SessionView]:
        if t not in self._active:
            self._active[t] = self.st.active_sessions_at(t)
        return next((v for v in self._active[t] if v.key == key and v.pid == pid), None)

    def _single(self, view: SessionView) -> List[float]:
        actors, kind = self.st.model.actors, view.key.split(":", 1)[0]
        if kind == "explicit":
            exp = actors.explicit_by_id(view.key.split(":", 1)[1])
            return [t for t in self.times if exp is not None and _explicit_active(self.st, exp, t) is not None]
        if kind == "job":
            job = next((j for j in actors.jobs if "job:%s" % j.id == view.key), None)
            return [t for t in self.times if job is not None and job_pid(job, t) == view.pid]
        crowd_id, _, j = view.key[len("crowd:"):].rpartition(":")
        crowd = next((c for c in actors.crowds if c.id == crowd_id), None)
        if crowd is None or crowd.state != "active":
            return []
        return [t for t in self.times if _crowd_pid(crowd, int(j), t) == view.pid]

    def _extra(self, views: Sequence[SessionView]) -> Dict[Tuple[str, int], List[float]]:
        """SESSION_SOURCES 补的会话:逐个样本时刻看它在不在活跃的补会话里。"""
        out: Dict[Tuple[str, int], List[float]] = {(v.key, v.pid): [] for v in views}
        for t in (self.times if views else []):
            for v in extra_active(self.st, t):
                if (v.key, v.pid) in out:
                    out[(v.key, v.pid)].append(t)
        return out

    def _pool(self, views: Sequence[SessionView]) -> Dict[Tuple[str, int], List[float]]:
        groups: Dict[str, Dict[Tuple[str, int], List[SessionView]]] = {}
        for v in views:
            app, cohort, j = v.key[len("pool:"):].rsplit(":", 2)
            groups.setdefault(app, {}).setdefault((cohort, int(j)), []).append(v)
        out: Dict[Tuple[str, int], List[float]] = {(v.key, v.pid): [] for v in views}
        for app_name, interest in groups.items():
            app = pools.find(self.st.model.apps, app_name)
            for t in (self.times if app is not None else []):
                for slot_key in self._active_slots(app, t, interest):
                    slot = pools.slot(app, slot_key[0], slot_key[1], t)
                    for v in interest[slot_key]:
                        if slot is not None and slot.pid == v.pid:
                            out[(v.key, v.pid)].append(t)
        return out

    def _active_slots(self, app: pools.App, t: float, interest) -> Set[Tuple[str, int]]:
        """t 时刻这个应用活跃的槽里,属于关注对象的那些:人群占着且人群活跃的 + 普通业务挑中的。"""
        st = self.st
        taken = pool_taken(st, app, t)
        out: Set[Tuple[str, int]] = set()
        for cohort, m in _active_crowd_cover(st, app, t).items():
            out.update(k for k in interest if k[0] == cohort and k[1] < m)
        counts = [(c.name, int(c.count.value(t) + EPS)) for c in app.cohorts]
        n_slots = sum(n for _c, n in counts) - sum(taken.values())
        if n_slots <= 0 or not _has_load(st, app):
            return out
        ids = [_slot_at(counts, taken, i) for i in range(n_slots)]
        for idx in st.model.activity.chosen(app, t, ids):         # 与核心同一套挑槽,保证逐一相等
            if ids[idx] in interest:
                out.add(ids[idx])
        return out


def _active_crowd_cover(st, app: pools.App, t: float) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for crowd in st.model.actors.crowds:
        if crowd.instance != st.inst.name or not crowd.on_pool or crowd.state != "active":
            continue
        papp, cohort = _pool_of(st, crowd)
        if papp is not None and papp.name == app.name:
            out[cohort] = max(out.get(cohort, 0), crowd_size(st, crowd, t))
    return out


def _slot_at(counts: Sequence[Tuple[str, int]], taken: Mapping[str, int], idx: int) -> Optional[Tuple[str, int]]:
    """候选槽(各批次去掉人群占的前几个)里第 idx 个 → (批次, 槽号)。"""
    for name, n in counts:
        m = taken.get(name, 0)
        avail = max(0, n - m)
        if idx < avail:
            return name, m + idx
        idx -= avail
    return None


def _crowd_pid(crowd: Crowd, j: int, t: float) -> Optional[int]:
    """不借连接池的人群第 j 个成员在 t 时刻的线程号(此刻没有这个成员返回 None)。"""
    if int(crowd.count.value(t) + EPS) <= j:
        return None
    start = pools.rise_time(crowd.count, j + 1, t)
    start = crowd.count.points[0][0] if start is None else start
    return thread_id("crowd", crowd.id, j, round(start, 3))
