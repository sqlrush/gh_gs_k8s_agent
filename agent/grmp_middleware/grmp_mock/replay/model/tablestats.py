"""表级统计的统一口径(pg_stat_user_tables / pg_class):各家族(env、health、vacuum、sqltune、proctune …)都从这里取,
保证同一张表的活元组、死元组、最近清理 / 收集时刻、reltuples / relpages 处处一致。

世界文件写法(tables[].stats,全部可选):
  stats:
    last_autovacuum: T-2h41m                    # 单个时刻,或时刻列表 [D-1 03:10:00, T-2h41m](取 ≤ t 的最后一个)
    last_autoanalyze: [D-1 03:12:00, T-2h40m]
    last_vacuum: ... / last_analyze: ...         # 手工
    n_dead_ratio: 0.004                          # 死元组占活元组比例(不写 n_dead_tup 时用)
    n_dead_tup: [[T-2h, 1000], [T, 5000]]        # 曲线,优先于比例
    n_mod_since_analyze: 曲线                     # 不写按表计数器在最近一次收集之后的增删改推算
    reltuples: 曲线 / relpages: 曲线              # 直接覆盖 pg_class(如统计记成 0 行)
    autovacuum_count: 37 / autoanalyze_count: 41 / vacuum_count / analyze_count   # 自统计重置的次数基数
口径:
  - n_live_tup = 此刻行数;reltuples / relpages = 最近一次 收集或清理 那一刻的行数 / 本体页数(PG 的 VACUUM 也会刷新)。
  - 从未收集过的表 reltuples = 0、relpages = 0。
  - 备库:pg_stat_* 只记本机活动,活 / 死元组为 0、last_* 为空(待核实);pg_class 随 WAL 回放与主库一致。
  - 自动清理 / 收集只写了最近几次时:更早的时刻按「同一钟点每天一次」往前推(不早于建表),
    所以问到第一条之前的时刻也不会变成「从未收集」。手工的 last_vacuum / last_analyze 不推。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from .. import noise, series
from ..series import Curve
from ..world import WorldDoc, WorldError
from .catalog import PAGE, Catalog, Table

EVENT_KINDS = ("last_vacuum", "last_autovacuum", "last_analyze", "last_autoanalyze")
_COUNT_OF = {"last_vacuum": "vacuum_count", "last_autovacuum": "autovacuum_count",
             "last_analyze": "analyze_count", "last_autoanalyze": "autoanalyze_count"}
_MOD_KEYS = ("n_tup_ins", "n_tup_upd", "n_tup_del")


@dataclass(frozen=True)
class StatsSpec:
    """一张表的统计设定(编译期解析好)。"""
    events: Mapping[str, Tuple[float, ...]]
    count_base: Mapping[str, int]
    dead_curve: Optional[Curve]
    dead_ratio: float
    mod_curve: Optional[Curve]
    reltuples: Optional[Curve]
    relpages: Optional[Curve]


@dataclass(frozen=True)
class TableStat:
    """某实例某时刻一张表的统计;时刻字段是场景时刻(秒,相对 T),投影器用 st.local() 转本地时间。"""
    n_live_tup: int
    n_dead_tup: int
    n_mod_since_analyze: int
    last_vacuum: Optional[float]
    last_autovacuum: Optional[float]
    last_analyze: Optional[float]
    last_autoanalyze: Optional[float]
    vacuum_count: int
    autovacuum_count: int
    analyze_count: int
    autoanalyze_count: int
    reltuples: float
    relpages: int
    counters: Mapping[str, float]          # 表计数器(seq_scan、idx_scan、n_tup_* …,同 st.table_counters)

    @property
    def last_any_analyze(self) -> Optional[float]:
        return _latest(self.last_analyze, self.last_autoanalyze)

    @property
    def last_any_vacuum(self) -> Optional[float]:
        return _latest(self.last_vacuum, self.last_autovacuum)


def _latest(*vals: Optional[float]) -> Optional[float]:
    xs = [v for v in vals if v is not None]
    return max(xs) if xs else None


def _times(raw: Any, doc: WorldDoc, where: str) -> Tuple[float, ...]:
    if raw is None:
        return ()
    items = raw if isinstance(raw, list) else [raw]
    try:
        return tuple(sorted(doc.at(x) for x in items))
    except ValueError as exc:
        raise WorldError("%s 的时刻写法不对:%s" % (where, exc)) from exc


def _curve(raw: Any, doc: WorldDoc) -> Optional[Curve]:
    return None if raw is None else series.parse(raw, doc.question_clock)


def _spec(table: Table, doc: WorldDoc) -> StatsSpec:
    raw = dict(table.stats)
    where = "表 %s 的 stats" % table.qualified
    events = {k: _times(raw.get(k), doc, where + "." + k) for k in EVENT_KINDS}
    base = {}
    for kind, cnt in _COUNT_OF.items():
        if cnt in raw:
            base[cnt] = int(raw[cnt])
    return StatsSpec(events=events, count_base=base, dead_curve=_curve(raw.get("n_dead_tup"), doc),
                     dead_ratio=float(raw.get("n_dead_ratio", 0.0005)), mod_curve=_curve(raw.get("n_mod_since_analyze"), doc),
                     reltuples=_curve(raw.get("reltuples"), doc), relpages=_curve(raw.get("relpages"), doc))


def build(doc: WorldDoc, catalog: Catalog) -> Dict[str, StatsSpec]:
    return {t.qualified: _spec(t, doc) for t in catalog.tables}


def _last_le(times: Tuple[float, ...], t: float) -> Optional[float]:
    xs = [x for x in times if x <= t]
    return xs[-1] if xs else None


_DAILY = ("last_autovacuum", "last_autoanalyze")


def event_at(kind: str, times: Tuple[float, ...], t: float, created: Optional[float]) -> Optional[float]:
    """某类清理 / 收集事件在 t 时刻「最近一次」的场景时刻(不受主备、统计重置影响;自动类按每天往前推)。公开接口。"""
    x = _last_le(times, t)
    if x is None and times and kind in _DAILY:
        x = times[0] - math.ceil((times[0] - t) / 86400.0) * 86400.0
        if created is not None and x < created:
            return None
    return x


def _count(spec: StatsSpec, kind: str, stats_reset: float, t: float, table: str) -> int:
    """自统计重置以来的次数:世界给的基数(没给按距重置的天数估)+ 列出的、在 (重置, t] 内的事件数。"""
    cnt_key = _COUNT_OF[kind]
    listed = sum(1 for x in spec.events[kind] if stats_reset < x <= t)
    if cnt_key in spec.count_base:
        return spec.count_base[cnt_key] + listed
    if not spec.events[kind] or kind in ("last_vacuum", "last_analyze"):
        return listed
    days = max(0.0, (t - stats_reset) / 86400.0)
    per_day = 1.0 + 3.0 * noise.unit("stat-count", table, kind)
    return max(listed, int(days * per_day))


def _dead(spec: StatsSpec, table: Table, t: float) -> float:
    if spec.dead_curve is not None:
        return max(0.0, spec.dead_curve.value(t))
    bucket = math.floor(t / 300.0)
    return max(0.0, table.row_count(t) * spec.dead_ratio * (0.95 + 0.1 * noise.unit("dead", table.qualified, bucket)))


def table_stat(table: Table, spec: StatsSpec, t: float, stats_reset: float, standby: bool,
               counters_at: Callable[[float], Mapping[str, float]]) -> TableStat:
    """counters_at(t) 给该表此实例的表计数器(st.table_counters 的同一口径)。"""
    ev = {k: event_at(k, spec.events[k], t, getattr(table, "created", None)) for k in EVENT_KINDS}
    shown = {k: (None if standby or v is None or v < stats_reset else v) for k, v in ev.items()}
    refresh = _latest(*ev.values())                       # pg_class 随收集 / 清理刷新,备库经回放同样可见
    reltuples = spec.reltuples.value(t) if spec.reltuples else (table.row_count(refresh) if refresh is not None else 0.0)
    relpages = spec.relpages.value(t) if spec.relpages else (table.heap_bytes(refresh) / PAGE if refresh is not None else 0)
    counters = counters_at(t)
    if standby:
        live = dead = mod = 0
    else:
        live = int(round(table.row_count(t)))
        dead = int(round(_dead(spec, table, t)))
        mod = _mod_since(spec, t, _latest(ev["last_analyze"], ev["last_autoanalyze"]), stats_reset, counters, counters_at)
    counts = {_COUNT_OF[k]: (0 if standby else _count(spec, k, stats_reset, t, table.qualified)) for k in EVENT_KINDS}
    return TableStat(n_live_tup=live, n_dead_tup=dead, n_mod_since_analyze=mod, counters=dict(counters),
                     reltuples=float(round(reltuples)), relpages=int(relpages), **shown, **counts)


def _mod_since(spec: StatsSpec, t: float, last_analyze: Optional[float], stats_reset: float,
               now_counters: Mapping[str, float], counters_at: Callable[[float], Mapping[str, float]]) -> int:
    if spec.mod_curve is not None:
        return int(max(0.0, spec.mod_curve.value(t)))
    origin = max(stats_reset, last_analyze) if last_analyze is not None else stats_reset
    then = counters_at(origin) if origin > stats_reset else {}
    return int(max(0.0, sum(now_counters.get(k, 0.0) - then.get(k, 0.0) for k in _MOD_KEYS)))


_event_at = event_at          # 旧名,兼容已有调用
