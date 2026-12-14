"""落表的活跃会话采样(gs_asp)按分钟的计数:按应用(diag.asp_app_series)、按等待事件(diag.asp_wait_series)、
按语句(diag.asp_sql_series)。三者是同一批样本、同一批会话,每分钟的采样时刻数相同,摊开后的行数之和相等。

每个样本时刻的按应用行数直接取 proj-realtime 的 model/realtime_asp.asp_counts(全库唯一口径:只采活跃会话,
事务内空闲 / 空闲的不进,常驻后台线程与采集会话不进,与 State.active_sessions_at 逐一相等)。由此:
  - 一个样本时刻一行都没有时,gs_asp 里就没有这个 sampleid,所以「采样时刻数」只数有行的时刻;
    一分钟内一个样本都没有的分钟整个不出现(SQL 的 m 子查询从 gs_asp 的行里数)。
  - 按库过滤(databaseid):asp_counts 只按应用分,应用所在的库取连接池(apps)的库,
    不在连接池里的取人群 / 明确会话 / 作业上写的库(同名应用写了不同库时取第一个,待核实)。
"""
from __future__ import annotations

import functools
from typing import Callable, Dict, Hashable, List, Optional, Tuple

from . import realtime_asp
from .platform_nodes import memo
from .session_types import SessionView

CPU_EVENT = "none"          # gs_asp.event 为空(在 CPU 上跑):脚本里 COALESCE(NULLIF(event, ''), 'none')


@functools.lru_cache(maxsize=32)
def _app_db(model, instance: str) -> Tuple[Tuple[str, str], ...]:
    out: Dict[str, str] = {}
    for app in model.apps:
        if app.instance == instance:
            out.setdefault(app.name, app.db)
    acts = model.actors
    for item in tuple(acts.crowds) + tuple(acts.explicit) + tuple(acts.jobs):
        if item.instance == instance and getattr(item, "app", None):
            out.setdefault(item.app, item.db)
    return tuple(sorted(out.items()))


def minute_series(st, a: float, b: float, db: Optional[str]) -> List[Tuple[float, int, Dict[str, int]]]:
    """[a, b] 内按分钟:(分钟起点的场景时刻, 有行的采样时刻数, {应用: 行数})。db 为 None 表示不限库。"""
    app_db = dict(_app_db(st.model, st.inst.name))
    rows: Dict[float, List] = {}
    for t in st.asp_times(a, b):
        counts = realtime_asp.asp_counts(st, t)
        if not any(n > 0 for n in counts.values()):
            continue
        cur = rows.setdefault(minute_floor(st, t), [0, {}])
        cur[0] += 1
        for app, n in counts.items():
            if n > 0 and (db is None or app_db.get(app) == db):
                cur[1][app] = cur[1].get(app, 0) + n
    return [(m, v[0], v[1]) for m, v in sorted(rows.items())]


def minute_floor(st, t: float) -> float:
    """t 所在本地分钟的起点(场景秒)。结果要当分组键用:锚点带小数秒时,同一分钟里不同样本减出来的值
    末几位会不同,取到毫秒让它们落到同一个键上。"""
    loc = st.local(t)
    start = t - (loc.second + loc.microsecond / 1e6)
    key = round(start, 3)
    # 舍到毫秒可能落在分钟起点之前(锚点 .6417558 → xx:xx:59.999756),投影截到秒就早了一分钟:往后补 1 毫秒
    return round(key + 0.001, 3) if key < start - 1e-9 else key


# -- 按等待事件 / 按语句(逐个会话) -------------------------------------------------------------

def sample_views(st, t: float) -> Tuple[SessionView, ...]:
    """样本时刻 t 落进 gs_asp 的会话:只活跃、不含后台线程与采集会话自己(条数与 asp_counts 逐一相等)。
    同一实例同一时刻的样本不变,按世界缓存(按等待、按语句两条脚本与相邻时刻的调用共用)。"""
    def calc() -> Tuple[SessionView, ...]:
        return tuple(v for v in st.active_sessions_at(t) if v.kind not in ("background", "self"))
    return memo(st.model, ("asp-views", st.inst.name, t), calc)


def wait_event(view: SessionView) -> str:
    """gs_asp.event 的口径(realtime_asp.asp_event):等锁为锁类型,其余为事件 / 状态名,在 CPU 上为 none。"""
    return realtime_asp.asp_event(view) or CPU_EVENT


def minute_groups(st, a: float, b: float, key: Callable[[SessionView], Hashable]
                  ) -> List[Tuple[float, int, Dict[Hashable, int]]]:
    """[a, b] 内按分钟:(分钟起点的场景时刻, 有行的采样时刻数, {key(会话): 行数})。采样时刻数的口径同 minute_series。"""
    rows: Dict[float, List] = {}
    for t in st.asp_times(a, b):
        views = sample_views(st, t)
        if not views:
            continue
        cur = rows.setdefault(minute_floor(st, t), [0, {}])
        cur[0] += 1
        for v in views:
            k = key(v)
            cur[1][k] = cur[1].get(k, 0) + 1
    return [(m, v[0], v[1]) for m, v in sorted(rows.items())]
