"""内存与清理家族(memanalyze / vacuum)的世界小节:`memvac`。全部可选,统一环境的默认值在 _base/memvac.yaml。

写法(各键都可省,省了用本模块的默认值;默认值与 _base/memvac.yaml 一致):

  memvac:
    memory:
      init_mb: [2.6, 4.1]              # dbe_perf.session_memory.init_mem:会话进执行器前已分配的内存(MB)范围
      night_peak_session_mb: 8600      # 动态内存峰值 = 共享上下文 + 这个数(历史上会话内存合计最高的那次,夜间批量)
                                       # 世界 memory.peak_mb 写了就用它(可写曲线);两者都不超过 max_dynamic_mb
      contexts:                        # 会话「常驻部分」的上下文拆分:名字: [份额, 空闲比例, 父上下文, 形态]
        CachedPlan: [0.2594, 0.0586, SessionCacheMemoryContext, each]   # each = 每个计划一个上下文(8–12 KB 一个)
        TempSmallContextGroup: [0.0209, 0.08, ThreadTopMemoryContext, count]  # count = usedsize 记的是小上下文个数
    sql_mem:                           # 按 SQL 指定执行中那部分内存怎么拆(不写按 SQL 文本猜)
      "2840416633":
        contexts:                      # name 里可写 {pid};share 是占「执行部分」的比例,mb 是固定值(优先)
          - {name: ExecutorState, parent: PortalHeapMemory, share: 0.3}
          - {name: "HashJoin_{pid}", parent: ExecutorState, share: 0.7}
    sort_hash:                         # dbe_perf.statement 的排序 / 哈希:每次执行的量(KB)与次数
      "2731198806": {sort_count: 1, sort_kb: 2048, sort_spill_kb: 0, hash_count: 1, hash_kb: 6144, hash_spill_kb: 0}
    wlm:
      cost: {"2731198806": 268000}     # 估算代价(不写按表的块数 / 行数估)
      peak_mb: {"2731198806": 38}      # 资源监控记的单语句内存峰值(不写按 SQL 的 mem_mb,再按代价估)
    autovacuum:
      speed_mb_s: 24                   # 清理读表的速度,用来从 last_autovacuum 倒推本轮的开始时刻
      round_s: {trade.t_order: 59m}    # 按表直接给一轮清理的时长(优先于 speed_mb_s;如清不掉东西、只扫部分页的空跑轮)
      from_stats: true                 # 由用户表 stats.last_autovacuum 里的结束时刻倒推 worker(默认开)
      workers:                         # 指定的 worker:table 必填;start / end 用时刻写法;end 不写表示还在跑
                                       # (同一张表由统计倒推的轮次与它时段重叠的让位,不重叠的照常出现)
        - {table: acct.t_hist, start: D0 14:00:00, end: D0 14:53:01, wraparound: true, analyze: false, db: coredb}
      sweep:                           # 系统表上周期性的小清理(统一环境里「偶尔有 1 个 worker」的来源)
        - {table: pg_catalog.statement_history, db: postgres, period: 15m, duration: 9s, phase: 2m}
    xid:
      table_age: {acct.t_acct_txn: 1872550916}   # 表在 T 时刻的事务号年龄(也可写在 tables[].stats.freeze_age)
      table_age_range: [380000000, 1650000000]   # 没写的用户表按表名在这个范围里取(统一环境都在 60% 以下)
      catalog_age_range: [300000000, 420000000]  # 系统表
      catalog_age: {postgres: 607394118}          # 某个库最老的那张系统表在 T 时刻的年龄(该库的其余系统表在它之下)
      in_flight: [4, 40]                          # 快照 xmin 比下一个事务号小多少(正在提交的短事务)

复制槽的 xmin / catalog_xmin 写在 replication.slots(health 家族的 model/health_repl.py),两阶段事务写在
health.prepared_xacts(model/health_cfg.py),这里不另起一份。

形态:share 先按名字归一,再用 noise.split_int 把一个会话的字节数精确拆开(分项之和 = 会话内存)。
"""
from __future__ import annotations

import weakref
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from .. import series, timespec
from ..series import Curve
from ..world import WorldDoc, WorldError

# 会话常驻部分的上下文:名字 → (份额, 空闲比例, 父上下文, 形态)。份额按剧本 MEM-5 的 471 个会话合计反推。(父子关系待核实)
DEFAULT_CONTEXTS: Mapping[str, Tuple[float, float, str, str]] = {
    "LocalSysCacheTopMemoryContext": (0.3016, 0.064, "ThreadTopMemoryContext", "one"),
    "CachedPlan": (0.2594, 0.0586, "SessionCacheMemoryContext", "each"),
    "StorageTopMemoryContext": (0.2119, 0.0477, "ThreadTopMemoryContext", "one"),
    "CachedPlanSource": (0.1053, 0.0693, "SessionCacheMemoryContext", "each"),
    "LocalSysCacheShareMemoryContext": (0.05, 0.31, "LocalSysCacheTopMemoryContext", "one"),
    "ThreadTopMemoryContext": (0.025, 0.093, "", "one"),
    "TempSmallContextGroup": (0.0209, 0.08, "ThreadTopMemoryContext", "count"),
    "LocalSysCacheMyDBMemoryContext": (0.012, 0.44, "LocalSysCacheTopMemoryContext", "one"),
    "SessionCacheMemoryContext": (0.0075, 0.10, "ThreadTopMemoryContext", "one"),
    "MessageContext": (0.004, 0.62, "ThreadTopMemoryContext", "one"),
    "LOCALLOCK hash": (0.0024, 0.21, "ThreadTopMemoryContext", "one"),
}
_FORMS = frozenset({"one", "each", "count"})


@dataclass(frozen=True)
class CtxShare:
    name: str
    share: float
    free: float
    parent: str
    form: str


@dataclass(frozen=True)
class SqlCtx:
    name: str
    parent: str
    share: float
    mb: Optional[float]


@dataclass(frozen=True)
class WorkerSpec:
    table: str
    start: float
    end: Optional[float]
    db: str
    wraparound: bool
    analyze: bool
    pid: Optional[int]
    mem_mb: Optional[float]


@dataclass(frozen=True)
class SweepSpec:
    table: str
    db: str
    period: float
    duration: float
    phase: float


@dataclass(frozen=True)
class MemvacCfg:
    init_mb: Tuple[float, float]
    night_peak_session_mb: float
    peak_curve: Optional[Curve]
    contexts: Tuple[CtxShare, ...]
    sql_mem: Mapping[int, Tuple[SqlCtx, ...]]
    sort_hash: Mapping[int, Mapping[str, float]]
    wlm_cost: Mapping[int, float]
    wlm_peak: Mapping[int, float]
    speed_mb_s: float
    round_s: Mapping[str, float]
    from_stats: bool
    workers: Tuple[WorkerSpec, ...]
    sweep: Tuple[SweepSpec, ...]
    table_age: Mapping[str, float]
    table_age_range: Tuple[float, float]
    catalog_age_range: Tuple[float, float]
    catalog_age: Mapping[str, float]
    in_flight: Tuple[int, int]


# -- 解析 ---------------------------------------------------------------------------

def _mapping(raw: Any, where: str) -> Mapping[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise WorldError("%s 要写成映射" % where)
    return raw


def _pair(raw: Any, default: Tuple[float, float], where: str) -> Tuple[float, float]:
    if raw is None:
        return default
    if not isinstance(raw, Sequence) or isinstance(raw, str) or len(raw) != 2:
        raise WorldError("%s 要写成 [下限, 上限]" % where)
    lo, hi = float(raw[0]), float(raw[1])
    if hi < lo:
        raise WorldError("%s 的上限小于下限" % where)
    return lo, hi


def _contexts(raw: Any) -> Tuple[CtxShare, ...]:
    merged: Dict[str, Tuple[float, float, str, str]] = dict(DEFAULT_CONTEXTS)
    for name, item in _mapping(raw, "memvac.memory.contexts").items():
        if not isinstance(item, Sequence) or isinstance(item, str) or not 1 <= len(item) <= 4:
            raise WorldError("memvac.memory.contexts.%s 要写成 [份额, 空闲比例, 父上下文, 形态]" % name)
        old = merged.get(str(name), (0.0, 0.1, "ThreadTopMemoryContext", "one"))
        vals = list(item) + list(old[len(item):])
        if str(vals[3]) not in _FORMS:
            raise WorldError("memvac.memory.contexts.%s 的形态只能是 one / each / count" % name)
        merged[str(name)] = (float(vals[0]), float(vals[1]), str(vals[2] or ""), str(vals[3]))
    return tuple(CtxShare(n, s, f, p, form) for n, (s, f, p, form) in merged.items() if s > 0)


def _sql_mem(raw: Any) -> Dict[int, Tuple[SqlCtx, ...]]:
    out: Dict[int, Tuple[SqlCtx, ...]] = {}
    for sid, item in _mapping(raw, "memvac.sql_mem").items():
        ctxs = _mapping(item, "memvac.sql_mem.%s" % sid).get("contexts") or []
        parsed = []
        for c in ctxs:
            if not isinstance(c, Mapping) or "name" not in c:
                raise WorldError("memvac.sql_mem.%s.contexts 的元素要写 name" % sid)
            parsed.append(SqlCtx(name=str(c["name"]), parent=str(c.get("parent", "ExecutorState")),
                                 share=float(c.get("share", 0.0)), mb=float(c["mb"]) if "mb" in c else None))
        out[int(sid)] = tuple(parsed)
    return out


def _num_map(raw: Any, where: str) -> Dict[int, float]:
    return {int(k): float(v) for k, v in _mapping(raw, where).items()}


def _worker(item: Any, doc: WorldDoc, default_db: str) -> WorkerSpec:
    if not isinstance(item, Mapping) or "table" not in item or "start" not in item:
        raise WorldError("memvac.autovacuum.workers 的元素要写 table 与 start:%r" % (item,))
    return WorkerSpec(table=str(item["table"]), start=doc.at(item["start"]), end=doc.at_or_none(item.get("end")),
                      db=str(item.get("db", default_db)), wraparound=bool(item.get("wraparound", False)),
                      analyze=bool(item.get("analyze", False)),
                      pid=int(item["pid"]) if "pid" in item else None,
                      mem_mb=float(item["mem_mb"]) if "mem_mb" in item else None)


def _sweep(item: Any, default_db: str) -> SweepSpec:
    if not isinstance(item, Mapping) or "table" not in item or "period" not in item:
        raise WorldError("memvac.autovacuum.sweep 的元素要写 table 与 period:%r" % (item,))
    period = timespec.duration(item["period"])
    if period <= 0:
        raise WorldError("memvac.autovacuum.sweep.%s 的 period 要大于 0" % item["table"])
    return SweepSpec(table=str(item["table"]), db=str(item.get("db", default_db)), period=period,
                     duration=timespec.duration(item.get("duration", "6s")), phase=timespec.duration(item.get("phase", 0)))


def _round_s(raw: Any) -> Dict[str, float]:
    out = {}
    for table, dur in _mapping(raw, "memvac.autovacuum.round_s").items():
        sec = timespec.duration(dur)
        if sec <= 0:
            raise WorldError("memvac.autovacuum.round_s.%s 要大于 0" % table)
        out[str(table).lower()] = float(sec)
    return out


def _table_ages(doc: WorldDoc, raw: Any) -> Dict[str, float]:
    ages = {str(k).lower(): float(v) for k, v in _mapping(raw, "memvac.xid.table_age").items()}
    for t in doc.raw.get("tables") or []:
        stats = (t or {}).get("stats") or {}
        if "freeze_age" in stats:
            ages[str(t["name"]).lower()] = float(stats["freeze_age"])
    return ages


def build(doc: WorldDoc) -> MemvacCfg:
    spec = _mapping(doc.section("memvac"), "memvac")
    mem = _mapping(spec.get("memory"), "memvac.memory")
    wlm = _mapping(spec.get("wlm"), "memvac.wlm")
    av = _mapping(spec.get("autovacuum"), "memvac.autovacuum")
    xid = _mapping(spec.get("xid"), "memvac.xid")
    db = str(doc.raw.get("business_db", "postgres"))
    peak_raw = (doc.section("memory") or {}).get("peak_mb")
    lo_f, hi_f = _pair(xid.get("in_flight"), (4, 40), "memvac.xid.in_flight")
    return MemvacCfg(
        init_mb=_pair(mem.get("init_mb"), (2.6, 4.1), "memvac.memory.init_mb"),
        night_peak_session_mb=float(mem.get("night_peak_session_mb", 8600)),
        peak_curve=None if peak_raw is None else series.parse(peak_raw, doc.question_clock),
        contexts=_contexts(mem.get("contexts")),
        sql_mem=_sql_mem(spec.get("sql_mem")),
        sort_hash={int(k): dict(_mapping(v, "memvac.sort_hash.%s" % k))
                   for k, v in _mapping(spec.get("sort_hash"), "memvac.sort_hash").items()},
        wlm_cost=_num_map(wlm.get("cost"), "memvac.wlm.cost"),
        wlm_peak=_num_map(wlm.get("peak_mb"), "memvac.wlm.peak_mb"),
        speed_mb_s=max(1.0, float(av.get("speed_mb_s", 24))),
        round_s=_round_s(av.get("round_s")),
        from_stats=bool(av.get("from_stats", True)),
        workers=tuple(_worker(w, doc, db) for w in av.get("workers") or []),
        sweep=tuple(_sweep(s, db) for s in av.get("sweep") or []),
        table_age=_table_ages(doc, xid.get("table_age")),
        table_age_range=_pair(xid.get("table_age_range"), (380e6, 1650e6), "memvac.xid.table_age_range"),
        catalog_age_range=_pair(xid.get("catalog_age_range"), (300e6, 420e6), "memvac.xid.catalog_age_range"),
        catalog_age={str(k): float(v) for k, v in _mapping(xid.get("catalog_age"), "memvac.xid.catalog_age").items()},
        in_flight=(int(lo_f), int(hi_f)),
    )


_CACHE: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def of_model(model) -> MemvacCfg:
    """按世界缓存(世界编译一次、只读)。"""
    cfg = _CACHE.get(model)
    if cfg is None:
        cfg = build(model.doc)
        _CACHE[model] = cfg
    return cfg


def of(st) -> MemvacCfg:
    return of_model(st.model)
