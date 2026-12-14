"""SQL 负载:每条 SQL 在各时段每秒执行多少次、单次耗时怎么拆、读多少块。

世界文件写法(sqls 一节):
  - id: 1736620984                      # unique_sql_id
    text: "SELECT ... WHERE cust_no = $1 ..."
    app: order-svc
    user: ord_user
    kind: select                        # select / insert / update / delete / commit / ddl / call / other
    tables: {trade.t_order: {idx_scan: 1, tup_fetch: 18}}
    load:                               # 分段,后一段没写的字段沿用前一段
      - {from: start, rate: 50.3, ms: 5.80, cpu_ms: 4.00, io_ms: 0.58, blks_read: 1.5, blks_hit: 41, rows: 18}
      - {from: "D-1 20:00:03", ms: 61.30, io_ms: 55.69, blks_read: 75.03}
    slow: [{from: start, per_hour: 2, ms: [1000, 2400]}]   # 超过 1 秒、会落执行历史的那部分(可选)
昼夜系数(diurnal 一节,统一环境给):业务 SQL 的速率按场景钟点乘一个分段系数(白天 1,夜里低),
  diurnal: {hours: [[0, 0.14], [7, 0.55], [8, 1.0], [20, 0.45], [22, 0.2]], exclude_apps: [monitor-agent]}
  单条 SQL 写 `diurnal: false` 不乘(夜间批量这类自己写了分段的);没有 question_clock 时不生效。
停跑(quiesce 一节):表被排队的强锁挡住期间,碰这张表的 SQL(点名的和长尾的)都不再有新执行完成,
  由剧本里写的排队会话代表那些卡住的请求;单条 SQL 写 `quiesce: false` 不受影响。
  quiesce: [{tables: [trade.t_order], from: "D0 09:50:00", until: T+6m}]      # until 不写 = 一直停
  另两种挑法(可与 tables 同写,同写时要都满足):
  - writes: true —— 只停写事务里的语句(同步备掉线、提交卡在等同步时):kind 为 insert / update / delete / ddl 的,
    或任一分段写了 wal_bytes / wal_ms / sync_ms / tup_inserted / tup_updated / tup_deleted 的(带 sync_ms 的 COMMIT
    就是写事务的提交);只读的 COMMIT(这几项都不写)照常;
  - apps: [trade-svc, order-svc] —— 停这些应用的全部语句(连接池整个卡住,读也发不出来);各应用共用的语句
    (app 写成份额的 COMMIT 这类)要分到份额的应用全在名单里才停,只停一部分就在本题里把它拆成两条写。
周期形状(cycle):一段时间里按固定周期重复几种单次值(如每 10 分钟一轮扫描挤缓存):
      - {from: "D-1 20:00:03", until: T+2h, every: 10m, rate: 50.66,
         phases: [{at: 0, ms: 80, io_ms: 74.39}, {at: 212s, ms: 60.7, io_ms: 55.1}, {at: 400s, ms: 42, io_ms: 36.4}]}
    展开成普通分段;until 不写到下一段的 from 为止(最后一段不写 until 视为写错)。
单次耗时的分项:cpu_ms、io_ms(读数据文件)、wal_ms(写日志)、lock_ms、lwlock_ms、sync_ms(等同步备)、net_ms;
ms 减去分项之和记为「其余」。
解析 / 计划 / 重写耗时(可选):分段写 parse_ms、plan_ms、rewrite_ms(一般含在 cpu_ms 里),从这一段起时间模型的
PARSE / PLAN / REWRITE_TIME 按这三项记(model/aggregates.time_model),不再按固定比例拆;后面的分段沿用。
拼字面量、每次都要硬解析的语句这样写;用绑定变量、计划已缓存的语句可写很小的值。三项之和不能超过单次耗时扣掉排队等待(sync_ms、lock_ms)。每段同时编译出「单次等待次数」(键 w:<分项>):读数据文件按物理读块数,
等同步备与写日志每次 1 回,锁 / 轻量锁 / 网络按典型单次时长折算;等待事件次数 = 它的积分,只增不减。累计计数器 = 速率 × 单次值 的积分,再过一层时间扭曲(noise.warp),
于是整点窗口的增量与剧本一致、短时增速有自然起伏、只增不减。
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .. import noise, timespec
from ..world import WorldDoc, WorldError

PER_CALL = ("ms", "cpu_ms", "io_ms", "wal_ms", "lock_ms", "lwlock_ms", "sync_ms", "net_ms", "parse_ms", "plan_ms", "rewrite_ms",
            "blks_read", "blks_hit", "rows", "tup_fetched", "tup_returned", "tup_inserted", "tup_updated",
            "tup_deleted", "wal_bytes", "sort_count", "sort_spill", "hash_count", "hash_spill", "mem_mb",
            "hard_parse", "commits", "rollbacks", "temp_bytes")
COMPONENTS = ("cpu_ms", "io_ms", "wal_ms", "lock_ms", "lwlock_ms", "sync_ms", "net_ms")
SPLIT_KEYS = ("parse_ms", "plan_ms", "rewrite_ms")      # 显式的解析 / 计划 / 重写耗时(写了任一项,三项都按写的记,没写的为 0)
QUEUED_KEYS = ("sync_ms", "lock_ms")                    # 单次里排队等待的部分(等同步备落盘、等行锁)
DEFAULTS = {"ms": 1.0, "cpu_ms": None, "hard_parse": 0.0}
# 单次等待的典型时长(ms),用来把分项耗时折算成等待次数;读数据文件优先按块数
WAIT_UNIT_MS = {"io_ms": 0.4, "wal_ms": None, "lock_ms": 8.0, "lwlock_ms": 0.15, "sync_ms": None, "net_ms": 0.08}


def wait_counts(cur: Mapping[str, float]) -> Dict[str, float]:
    """一次执行里各分项的等待次数(键 w:<分项>)。"""
    out = {}
    for comp, unit in WAIT_UNIT_MS.items():
        ms = float(cur.get(comp) or 0.0)
        if ms <= 0:
            out["w:" + comp] = 0.0
        elif comp == "io_ms" and float(cur.get("blks_read") or 0.0) > 0:
            out["w:" + comp] = float(cur["blks_read"])
        elif unit is None:
            out["w:" + comp] = 1.0
        else:
            out["w:" + comp] = ms / unit
    return out


@dataclass(frozen=True)
class Diurnal:
    """按场景钟点的每日分段系数(24 个整点各一个值)。"""
    factors: Tuple[float, ...]
    clock0: float                       # 场景时刻 0(提问时刻)对应的钟点秒数

    def value(self, t: float) -> float:
        return self.factors[int(((self.clock0 + t) % 86400.0) // 3600.0)]

    def antiderivative(self, t: float) -> float:
        days, rem = divmod(self.clock0 + t, 86400.0)
        h = int(rem // 3600.0)
        return (days * sum(self.factors) + sum(self.factors[:h])) * 3600.0 + self.factors[h] * (rem - h * 3600.0)

    def integral(self, a: float, b: float) -> float:
        return self.antiderivative(b) - self.antiderivative(a) if b > a else 0.0


def build_diurnal(doc: WorldDoc) -> Optional[Diurnal]:
    spec = doc.section("diurnal") or {}
    if not spec or not doc.question_clock:
        return None
    marks = sorted((int(h), float(f)) for h, f in spec.get("hours") or [])
    if not marks or marks[0][0] != 0 or any(not 0 <= h < 24 for h, _ in marks):
        raise WorldError("diurnal.hours 要从 0 点写起、钟点在 0–23 之间")
    factors = []
    for h in range(24):
        factors.append([f for mh, f in marks if mh <= h][-1])
    return Diurnal(tuple(factors), timespec.clock_seconds(doc.question_clock))


@dataclass(frozen=True)
class Segment:
    t0: float
    t1: float
    rate: float
    per_call: Mapping[str, float]

    def overlap(self, a: float, b: float) -> float:
        return max(0.0, min(b, self.t1) - max(a, self.t0))


@dataclass(frozen=True)
class SlowSpec:
    t0: float
    t1: float
    per_hour: float
    ms_min: float
    ms_max: float


@dataclass(frozen=True)
class Sql:
    id: int
    text: str
    app: str
    user: str
    db: str
    kind: str
    instance: str
    segments: Tuple[Segment, ...]
    tables: Mapping[str, Mapping[str, float]]
    slow: Tuple[SlowSpec, ...]
    events: Mapping[str, str]
    extra: Mapping[str, Any] = field(default_factory=dict)
    shares: Mapping[str, float] = field(default_factory=dict)
    diurnal: Optional[Diurnal] = None

    def _factor(self, t: float) -> float:
        return self.diurnal.value(t) if self.diurnal else 1.0

    def share(self, app: str) -> float:
        """这条 SQL 的执行有多大比例来自某个应用(COMMIT 这类各应用都发的语句按比例分摊)。"""
        if self.shares:
            return float(self.shares.get(app, 0.0))
        return 1.0 if app == self.app else 0.0

    def segment_at(self, t: float) -> Optional[Segment]:
        for seg in self.segments:
            if seg.t0 <= t < seg.t1:
                return seg
        return None

    def rate(self, t: float) -> float:
        seg = self.segment_at(t)
        return seg.rate * self._factor(t) if seg else 0.0

    def per_call(self, t: float, key: str) -> float:
        seg = self.segment_at(t) or (self.segments[-1] if self.segments else None)
        return float(seg.per_call.get(key, 0.0)) if seg else 0.0

    def concurrency(self, t: float) -> float:
        """此刻平均有几个会话在执行它 = 每秒次数 × 单次秒数。"""
        seg = self.segment_at(t)
        return seg.rate * self._factor(t) * seg.per_call.get("ms", 0.0) / 1000.0 if seg else 0.0

    def total(self, key: str, a: float, b: float) -> float:
        """[a, b) 内的累计量(未扭曲)。key = "calls" 或单次字段名。"""
        out = 0.0
        for seg in self.segments:
            ov = seg.overlap(a, b)
            if ov <= 0:
                continue
            per = 1.0 if key == "calls" else float(seg.per_call.get(key, 0.0))
            if self.diurnal is not None:
                ov = self.diurnal.integral(max(a, seg.t0), min(b, seg.t1))
            out += seg.rate * per * ov
        return out

    def other_ms(self, t: float) -> float:
        return max(0.0, self.per_call(t, "ms") - sum(self.per_call(t, k) for k in COMPONENTS))

    def explicit_split(self) -> Optional["Sql"]:
        """只留写了 parse_ms / plan_ms / rewrite_ms 的分段的同一条 SQL(编号不变,累计过同一层时间扭曲);没有这种分段返回 None。
        时间模型用它把这部分执行按显式值记(调用方走 Workload.explicit_split,有缓存)。"""
        segs = tuple(g for g in self.segments if any(k in g.per_call for k in SPLIT_KEYS))
        return dataclasses.replace(self, segments=segs) if segs else None


def _expand_cycles(items: Sequence[Mapping[str, Any]], doc: WorldDoc, sid: Any) -> List[Dict[str, Any]]:
    """把带 every / phases 的分段展开成普通分段(from 写成场景秒数)。"""
    out: List[Dict[str, Any]] = []
    for i, it in enumerate(items):
        if "every" not in it:
            out.append(dict(it))
            continue
        t0 = doc.instance_start if it.get("from", "start") == "start" else doc.at(it["from"])
        nxt = items[i + 1].get("from") if i + 1 < len(items) else None
        end_spec = it.get("until", nxt)
        if end_spec is None:
            raise WorldError("SQL %s 的周期分段要写 until(或后面再接一段)" % sid)
        t1, every = doc.at(end_spec), timespec.duration(it["every"])
        phases = sorted(({**p, "_at": timespec.duration(p.get("at", 0))} for p in it.get("phases") or []),
                        key=lambda p: p["_at"])
        if every <= 0 or not phases or phases[0]["_at"] != 0 or phases[-1]["_at"] >= every:
            raise WorldError("SQL %s 的周期分段:every 要大于 0,phases 从 at: 0 开始且都在一个周期内" % sid)
        common = {k: v for k, v in it.items() if k not in ("from", "until", "every", "phases")}
        k, first = 0, len(out)
        while t0 + k * every < t1:
            for p in phases:
                at = t0 + k * every + p["_at"]
                if at < t1:
                    out.append({**common, **{x: y for x, y in p.items() if x not in ("at", "_at")}, "from": at})
            k += 1
        out[first] = {**out[first], "_cycle_start": True}
        if end_spec != nxt:
            out.append({"from": t1, "_cycle_end": True})      # 周期结束后回到周期前的速率与单次值
    return out


def _segments(spec: Mapping[str, Any], doc: WorldDoc, sid: Any) -> Tuple[Segment, ...]:
    items = _expand_cycles(spec.get("load") or [], doc, sid)
    if not items:
        return ()
    starts, per, rates, prev = [], [], [], dict(DEFAULTS)
    rate = 0.0
    saved = (dict(prev), rate)
    for it in items:
        frm = it.get("from", "start")
        t0 = doc.instance_start if frm == "start" else doc.at(frm)
        if it.get("_cycle_start"):
            saved = (dict(prev), rate)
        if it.get("_cycle_end"):
            prev, rate = dict(saved[0]), saved[1]
        rate = _rate_of(it, rate)
        cur = dict(prev)
        cur.update({k: float(v) for k, v in it.items() if k in PER_CALL})
        if cur.get("cpu_ms") is None:
            cur["cpu_ms"] = cur["ms"]
        _check_components(cur, sid, frm)
        starts.append(t0)
        per.append({**cur, **wait_counts(cur)})
        rates.append(rate)
        prev = cur
    if any(b < a for a, b in zip(starts, starts[1:])):
        raise WorldError("SQL %s 的 load 分段要按时间先后排" % sid)
    ends = starts[1:] + [float("inf")]
    return tuple(Segment(a, b, r, p) for a, b, r, p in zip(starts, ends, rates, per))


def _rate_of(item: Mapping[str, Any], previous: float) -> float:
    """每秒次数:写 rate(次/秒)或 per_hour(次/小时),都没写沿用上一段。"""
    if "rate" in item:
        return float(item["rate"])
    if "per_hour" in item:
        return float(item["per_hour"]) / 3600.0
    return previous


def _check_components(cur: Mapping[str, float], sid: Any, frm: Any) -> None:
    parts = sum(float(cur.get(k) or 0.0) for k in COMPONENTS)
    if parts > cur["ms"] * 1.001 + 1e-9:
        raise WorldError("SQL %s 在 %s 起的分段:耗时分项之和 %.3f ms 超过单次耗时 %.3f ms" % (sid, frm, parts, cur["ms"]))
    split = sum(float(cur.get(k) or 0.0) for k in SPLIT_KEYS)
    room = cur["ms"] - sum(float(cur.get(k) or 0.0) for k in QUEUED_KEYS)
    if split > room * 1.001 + 1e-9:
        raise WorldError("SQL %s 在 %s 起的分段:解析 / 计划 / 重写耗时之和 %.3f ms 超过单次耗时扣掉排队等待后的 %.3f ms"
                         % (sid, frm, split, room))


def _slow(spec: Mapping[str, Any], doc: WorldDoc) -> Tuple[SlowSpec, ...]:
    items = spec.get("slow") or []
    starts = [doc.instance_start if it.get("from", "start") == "start" else doc.at(it["from"]) for it in items]
    ends = starts[1:] + [float("inf")]
    out = []
    for it, a, b in zip(items, starts, ends):
        lo, hi = (it.get("ms") or [1000, 3000])[:2]
        out.append(SlowSpec(a, b, float(it.get("per_hour", 0)), float(lo), float(hi)))
    return tuple(out)


_SQL_KEYS = frozenset({"id", "text", "app", "user", "db", "kind", "instance", "load", "tables", "slow", "events",
                       "diurnal", "quiesce"})


@dataclass(frozen=True)
class Quiesce:
    tables: frozenset
    t0: float
    t1: float
    writes: bool = False
    apps: frozenset = frozenset()

    def matches(self, sql: "Sql") -> bool:
        if self.tables and not (self.tables & set(sql.tables)):
            return False
        if self.writes and not is_write(sql):
            return False
        return not self.apps or _apps_of(sql) <= self.apps


WRITE_KINDS = frozenset({"insert", "update", "delete", "ddl"})
WRITE_MARKS = ("wal_bytes", "wal_ms", "sync_ms", "tup_inserted", "tup_updated", "tup_deleted")
_TABLE_WRITES = ("tup_inserted", "tup_updated", "tup_deleted", "n_tup_ins", "n_tup_upd", "n_tup_del")


def is_write(sql: "Sql") -> bool:
    """写事务里的语句:增删改与 DDL,或分段里有写日志 / 等同步 / 改行的量(带 sync_ms 的 COMMIT 即写事务的提交)。"""
    if sql.kind in WRITE_KINDS:
        return True
    if any(float(seg.per_call.get(k) or 0.0) > 0 for seg in sql.segments for k in WRITE_MARKS):
        return True
    return any(float((v or {}).get(k) or 0.0) > 0 for v in sql.tables.values() if isinstance(v, Mapping)
               for k in _TABLE_WRITES)


def _apps_of(sql: "Sql") -> frozenset:
    if sql.shares:
        return frozenset(a for a, w in sql.shares.items() if w > 0)
    return frozenset({sql.app})


def _quiesce_item(it: Mapping[str, Any], doc: WorldDoc) -> Quiesce:
    tabs, apps, writes = it.get("tables") or [], it.get("apps") or [], bool(it.get("writes", False))
    if (not tabs and not apps and not writes) or "from" not in it:
        raise WorldError("quiesce 的每一项要写 from,以及 tables / writes / apps 至少一样:%r" % (dict(it),))
    t1 = doc.at(it["until"]) if it.get("until") is not None else float("inf")
    return Quiesce(frozenset(str(x) for x in tabs), doc.at(it["from"]), t1, writes, frozenset(str(x) for x in apps))


def build_quiesce(doc: WorldDoc) -> Tuple[Quiesce, ...]:
    return tuple(_quiesce_item(it, doc) for it in doc.section("quiesce") or [])


def _cut(items: Sequence[Any], t0: float, t1: float, zero: Any) -> Tuple[Any, ...]:
    """把 [t0, t1) 内的分段换成 zero(分段) 的结果,边界处切开。items 要有 t0 / t1 字段。"""
    out = []
    for it in items:
        if it.t1 <= t0 or it.t0 >= t1:
            out.append(it)
            continue
        if it.t0 < t0:
            out.append(type(it)(**{**it.__dict__, "t1": t0}))
        out.append(zero(type(it)(**{**it.__dict__, "t0": max(it.t0, t0), "t1": min(it.t1, t1)})))
        if it.t1 > t1:
            out.append(type(it)(**{**it.__dict__, "t0": t1}))
    return tuple(out)


def apply_quiesce(sql: "Sql", windows: Sequence[Quiesce]) -> "Sql":
    if sql.extra.get("quiesce") is False or not windows:
        return sql
    segs, slow = sql.segments, sql.slow
    for w in windows:
        if not w.matches(sql):
            continue
        segs = _cut(segs, w.t0, w.t1, lambda g: Segment(g.t0, g.t1, 0.0, g.per_call))
        slow = _cut(slow, w.t0, w.t1, lambda g: SlowSpec(g.t0, g.t1, 0.0, g.ms_min, g.ms_max))
    return Sql(**{**sql.__dict__, "segments": segs, "slow": slow})


def _sql(spec: Mapping[str, Any], doc: WorldDoc, apps: Mapping[str, Any], default_db: str,
         wait_map: Mapping[str, str], diurnal: Optional[Diurnal] = None, excluded: Sequence[str] = ()) -> Sql:
    sid = spec.get("id")
    if sid is None or not spec.get("text"):
        raise WorldError("sqls 的元素要有 id 与 text:%r" % (dict(spec),))
    raw_app = spec.get("app", "")
    shares = {str(k): float(v) for k, v in raw_app.items()} if isinstance(raw_app, dict) else {}
    if shares:
        total = sum(shares.values()) or 1.0
        shares = {k: v / total for k, v in shares.items()}
    app = max(shares, key=shares.get) if shares else str(raw_app)
    app_spec = apps.get(app) or {}
    events = dict(wait_map)
    events.update(spec.get("events") or {})
    return Sql(id=int(sid), text=str(spec["text"]).strip(), app=app,
               user=str(spec.get("user", app_spec.get("user", ""))), db=str(spec.get("db", app_spec.get("db", default_db))),
               kind=str(spec.get("kind", _guess_kind(str(spec["text"])))), instance=str(spec.get("instance", "")),
               segments=_segments(spec, doc, sid), tables=dict(spec.get("tables") or {}), slow=_slow(spec, doc),
               events=events, extra={k: v for k, v in spec.items() if k not in _SQL_KEYS - {"quiesce"}}, shares=shares,
               diurnal=None if spec.get("diurnal") is False or app in excluded else diurnal)


def _guess_kind(text: str) -> str:
    head = text.strip().split(None, 1)[0].lower() if text.strip() else ""
    return {"select": "select", "with": "select", "insert": "insert", "update": "update", "delete": "delete",
            "commit": "commit", "call": "call", "alter": "ddl", "create": "ddl", "drop": "ddl"}.get(head, "other")


@dataclass(frozen=True)
class Workload:
    sqls: Tuple[Sql, ...]
    phase: float

    def by_id(self, sid: int) -> Optional[Sql]:
        return next((s for s in self.sqls if s.id == int(sid)), None)

    def require(self, sid: int) -> Sql:
        s = self.by_id(sid)
        if s is None:
            raise WorldError("世界里没有 SQL %s" % sid)
        return s

    def on(self, instance: str) -> Tuple[Sql, ...]:
        # 冻结的数据类:结果按实例缓存在 __dict__ 里(SQL 清单建好就不变,热路径每秒要查很多次)
        cache = self.__dict__.setdefault("_on_cache", {})
        if instance not in cache:
            cache[instance] = tuple(s for s in self.sqls if s.instance == instance)
        return cache[instance]

    def explicit_split(self, instance: str) -> Tuple[Sql, ...]:
        """本实例写了显式解析 / 计划 / 重写耗时的那部分执行(Sql.explicit_split),按实例缓存。"""
        cache = self.__dict__.setdefault("_split_cache", {})
        if instance not in cache:
            cache[instance] = tuple(x for x in (s.explicit_split() for s in self.on(instance)) if x is not None)
        return cache[instance]

    def of_app(self, instance: str, app: str) -> Tuple[Sql, ...]:
        cache = self.__dict__.setdefault("_app_cache", {})
        key = (instance, app)
        if key not in cache:
            cache[key] = tuple(s for s in self.on(instance) if s.share(app) > 0)
        return cache[key]

    def cum(self, sql: Sql, key: str, origin: float, t: float) -> float:
        """从 origin 到 t 的累计值(过时间扭曲)。origin 是计数器的清零时刻。"""
        x = max(origin, noise.warp("sql:%d" % sql.id, t, self.phase))
        return sql.total(key, origin, x)

    def window(self, sql: Sql, key: str, a: float, b: float, origin: float) -> float:
        return self.cum(sql, key, origin, b) - self.cum(sql, key, origin, a)

    def sum_cum(self, sqls: Iterable[Sql], key: str, origin: float, t: float) -> float:
        return sum(self.cum(s, key, origin, t) for s in sqls)


def build(doc: WorldDoc, default_db: str) -> Workload:
    apps = doc.section("apps") or {}
    wait_map = doc.section("wait_map") or {}
    primary = doc.primary().name
    diurnal = build_diurnal(doc)
    excluded = tuple((doc.section("diurnal") or {}).get("exclude_apps") or ())
    out = []
    named = list(doc.section("sqls") or [])
    from . import sql_forms, tail as tail_mod
    named_ids = [int(x["id"]) for x in named if "id" in x]
    forms = sql_forms.generate(doc, named_ids)                     # 拼字面量的应用:一个模板展开成多种写法
    specs = named + forms + tail_mod.generate(doc, named_ids + [int(x["id"]) for x in forms])
    quiesce = build_quiesce(doc)
    for spec in specs:
        sql = apply_quiesce(_sql(spec, doc, apps, default_db, wait_map, diurnal, excluded), quiesce)
        if not sql.instance:
            sql = Sql(**{**sql.__dict__, "instance": primary})
        out.append(sql)
    ids = [s.id for s in out]
    dup = {i for i in ids if ids.count(i) > 1}
    if dup:
        raise WorldError("SQL id 重复:%s" % ", ".join(map(str, sorted(dup))))
    return Workload(sqls=tuple(out), phase=doc.hour_phase)
