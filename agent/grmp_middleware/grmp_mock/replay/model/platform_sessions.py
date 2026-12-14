"""平台监控的会话类计数:在线会话、活跃会话、等待会话、等锁会话、最长事务。与库内 sessions 同源,只是不逐个构造。

口径(与 health.overview、pg_stat_activity 一致):
  - 在线会话 = 该时刻全部客户端会话(kind 不是 background;平台自己的采集连接不算,GRMP 那一条也不算);
  - 活跃会话 = 其中 state = active 的;等待会话 = 活跃且不在 CPU 上(在等某个事件)的;
  - 等锁会话 = 锁图里在等锁的会话;最长事务 = 在事务里(active / 事务内空闲)的会话里 xact_start 最早的那条的时长。
在线会话一次要几十毫秒(要把连接池里每个空闲槽都造出来),曲线一画就是上百个点,所以这里照 Activity.at 的同一套
组装顺序只**数**连接池的空闲槽(批次数量曲线 + 槽在不在),人群、明确会话、作业、补充会话照常构造;
单测保证与 len(客户端 sessions_at(t)) 逐点相等。结果按 (实例, 时刻) 缓存在世界上。
"""
from __future__ import annotations

from typing import Dict, List, Set, Tuple

from . import pools
from .platform_nodes import memo

BACKGROUND = "background"


def _client(v) -> bool:
    return v.kind != BACKGROUND


def _extra(st, t: float) -> list:
    from ..state import SESSION_SOURCES     # state 依赖模型包,放在函数里避免循环导入
    return [v for src in SESSION_SOURCES for v in src(st.model, st.inst.name, t)]


def _pool_count(app: pools.App, t: float, taken: Set[Tuple[str, int]]) -> int:
    n = 0
    for c in app.cohorts:
        for j in range(int(c.count.value(t) + pools.EPS)):
            if (c.name, j) not in taken and pools._slot_since(app, c, j, t) is not None:  # noqa: SLF001
                n += 1
    return n


def _online(st, t: float) -> int:
    act, actors, inst = st.model.activity, st.model.actors, st.inst.name
    taken: Dict[str, Set[Tuple[str, int]]] = {}
    n = 0
    for crowd in actors.crowds:
        if crowd.instance == inst:
            n += sum(1 for v in act._crowd_views(crowd, t, taken) if _client(v))  # noqa: SLF001
    for exp in actors.explicit:
        if exp.instance == inst:
            view = act.explicit_view(exp, t)
            n += 1 if view is not None and _client(view) else 0
    for job in actors.jobs:
        if job.instance == inst:
            view = act._job_view(job, t)                                       # noqa: SLF001
            n += 1 if view is not None and _client(view) else 0
    for app in st.model.apps:
        if app.instance == inst:
            n += _pool_count(app, t, taken.get(app.name, set()))
    return n + sum(1 for v in _extra(st, t) if _client(v))


def online(st, t: float) -> int:
    """t 时刻本实例的客户端会话数。"""
    return memo(st.model, ("plat-online", st.inst.name, t), lambda: _online(st, t))


def _active_views(st, t: float) -> list:
    return [v for v in st.active_sessions_at(t) if _client(v)]


def active_counts(st, t: float) -> Tuple[int, int]:
    """(活跃会话数, 其中在等事件的会话数)。"""
    def calc() -> Tuple[int, int]:
        views = _active_views(st, t)
        return len(views), sum(1 for v in views if not v.wait.on_cpu)
    return memo(st.model, ("plat-active", st.inst.name, t), calc)


def lock_counts(st, t: float) -> Dict[str, int]:
    """锁的条数(按 locktype 分 relation / tuple / other,另给 total)与等锁会话数 waiting。"""
    def calc() -> Dict[str, int]:
        rows = st.model.lock_graph(st.inst.name, t).rows      # 不含 GRMP 自己那一条
        rel = sum(1 for r in rows if r.lock.locktype == "relation")
        tup = sum(1 for r in rows if r.lock.locktype == "tuple")
        waiting = len({r.session.pid for r in rows if not r.granted})
        return {"relation": rel, "tuple": tup, "other": len(rows) - rel - tup, "total": len(rows), "waiting": waiting}
    return memo(st.model, ("plat-locks", st.inst.name, t), calc)


def longest_xact_s(st, t: float) -> float:
    """在事务里的客户端会话中最长的事务时长(秒);没有返回 0。"""
    def calc() -> float:
        views: List = st.model.activity.lock_relevant_at(st.inst.name, t) + [v for v in _extra(st, t) if v.active]
        starts = [v.xact_start for v in views if _client(v) and v.xact_start is not None and v.xact_start <= t]
        return max(0.0, t - min(starts)) if starts else 0.0
    return memo(st.model, ("plat-xact", st.inst.name, t), calc)
