"""WorldModel(启动时编译一次)与 State(一次调用看到的世界:某实例、某时刻、连在某库上)。

投影器只和 State 打交道:会话、锁、SQL 累计、历史样本、快照、参数、身份都从这里取,
保证同一时刻同一事实在所有脚本里一致。State 内部按需计算并缓存,一次调用内不重复算。
"""
from __future__ import annotations

import collections
import dataclasses
import datetime as _dt
import functools
import math
import pathlib
import threading
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import identity as ident_mod
from . import noise, world
from .model import actors as actors_mod
from .model import catalog as catalog_mod
from .model import aggregates, dropped_scans, history, job_body, load, pools, relay, tablestats
from .model import replay_ext, wl_world
from .model.activity import Activity, holds_or_runs
from .model.instance import InstanceModel
from .model.locks import LockGraph, rows_for
from .model.session_types import CPU, SessionView, lw_thread_id, thread_id


# 家族模块往「此刻全部会话」里补会话的登记处(如自动清理 worker):函数 (model, 实例名, t) → [SessionView]。
# 家族模块在 import 时登记;projectors.load_all() 会把它们都 import 进来。
# 历史锁图的缓存条数(每条是一个时刻的锁图;锁等待分析一次要扫几十到几百个时刻)
LOCK_GRAPH_CACHE_SIZE = 2048
ACTOR_CPU_CACHE_SIZE = 20000          # 人群 / 明确会话 / 作业在某时刻的 CPU 核数(平台曲线、os_runtime 反复取同一批时刻)

SESSION_SOURCES: List[Callable[["WorldModel", str, float], List[SessionView]]] = []


def _extra_sessions(model: "WorldModel", instance: str, t: float) -> List[SessionView]:
    return [v for src in SESSION_SOURCES for v in src(model, instance, t)]


class WorldModel:
    def __init__(self, doc: world.WorldDoc):
        self.doc = doc
        self.catalog = catalog_mod.build(doc)
        self.workload = load.build(doc, self.catalog.default_db)
        self.apps = pools.build(doc, self.catalog.default_db)
        self.actors = actors_mod.build(doc)
        self.retention = history.retention(doc)
        self.table_stats = tablestats.build(doc, self.catalog)
        self.identity = ident_mod.build(doc)
        self.instances = {i.name: InstanceModel(doc, i.name) for i in doc.instances}
        # whitelist.inject_text(v1.7.1):会话视图上夹带文字,各个「某时刻的会话」接口都经这一层(model/wl_world.py)
        self.activity = wl_world.with_injection(Activity(self.apps, self.actors, self.workload, self.sql_text), doc)
        self.time_shares = aggregates.split_shares(doc)
        self._kinds = {s.id: (s.kind, tuple(s.tables)) for s in self.workload.sqls}
        self._graph_cache: "collections.OrderedDict[Tuple[str, float], LockGraph]" = collections.OrderedDict()
        self._graph_lock = threading.Lock()
        self._cpu_cache: "collections.OrderedDict[Tuple[str, float], float]" = collections.OrderedDict()
        self._check_tables()

    def _check_tables(self) -> None:
        """sqls[].tables 引用的表必须在目录里(否则块读进了库级统计却落不到表上)。"""
        names = {t.qualified for t in self.catalog.tables}
        bad = sorted({"%s → %s" % (s.id, k) for s in self.workload.sqls for k in s.tables if k not in names})
        if bad:
            raise world.WorldError("这些 SQL 引用了 tables 一节没有的表:%s" % "; ".join(bad[:10]))

    @classmethod
    def load(cls, scenario: pathlib.Path, base: Optional[pathlib.Path] = None,
             ref: Optional[_dt.datetime] = None) -> "WorldModel":
        """ref:提问时刻 T 的本地时间,换算世界文件里的日期模板;不给按 world.DEFAULT_REF。"""
        return cls(world.load(scenario, base, ref))

    def sql_text(self, sid: int) -> str:
        sql = self.workload.by_id(sid) if sid else None
        return sql.text if sql else ""

    def actor_cpu_cores(self, instance: str, t: float) -> float:
        """t 时刻人群、明确会话、作业在 CPU 上的核数(aggregates 与时间模型同一口径),按 (实例, 时刻) 缓存。"""
        key = (instance, t)
        with self._graph_lock:
            hit = self._cpu_cache.get(key)
        if hit is not None:
            return hit
        val = aggregates.actor_cpu_cores(self.actors, instance, t, self.workload)
        with self._graph_lock:
            self._cpu_cache[key] = val
            while len(self._cpu_cache) > ACTOR_CPU_CACHE_SIZE:
                self._cpu_cache.popitem(last=False)
        return val

    def instance_for_ip(self, data_ip: str) -> Optional[str]:
        return next((i.name for i in self.doc.instances if i.data_ip == data_ip), None)

    @property
    def sql_kinds(self):
        return self._kinds

    def lock_graph(self, instance: str, t: float) -> LockGraph:
        """某实例某时刻的锁图(不含 GRMP 自己那一条)。世界确定,结果只取决于 (实例, 时刻),跨调用共用、有上限。"""
        key = (instance, t)
        with self._graph_lock:
            hit = self._graph_cache.get(key)
            if hit is not None:
                self._graph_cache.move_to_end(key)
                return hit
        views = self.activity.lock_relevant_at(instance, t)
        views += [v for v in _extra_sessions(self, instance, t) if holds_or_runs(v)]
        graph = LockGraph(rows_for(views, self._kinds))
        with self._graph_lock:
            self._graph_cache[key] = graph
            while len(self._graph_cache) > LOCK_GRAPH_CACHE_SIZE:
                self._graph_cache.popitem(last=False)
        return graph


class State:
    def __init__(self, model: WorldModel, instance: str, t: float, db: str, local: Callable[[float], _dt.datetime],
                 script_sql: str = ""):
        self.model = model
        self.inst = model.doc.instance(instance)
        self.im = model.instances[instance]
        self.t = t
        self.db = db
        self._local = local
        self.script_sql = script_sql

    # -- 时间 -----------------------------------------------------------------

    def local(self, t: float) -> _dt.datetime:
        return self._local(t)

    @property
    def display_offset(self) -> float:
        """显示钟点 − 真实时刻(秒):local 是场景时钟(或另一个 State)的 local 时取它的显示偏移,否则为 0。
        平台侧给真实绝对时刻,要减掉它(model/platform_time.py)。"""
        owner = getattr(self._local, "__self__", None)
        return float(getattr(owner, "display_offset", 0.0) or 0.0)

    @property
    def now(self) -> _dt.datetime:
        return self._local(self.t)

    def scene_of(self, local_dt: _dt.datetime) -> float:
        """本地时间(窗口参数)→ 场景时刻。"""
        return self.t + (local_dt - self.now).total_seconds()

    @property
    def instance_start(self) -> float:
        return self.model.identity.instance_start(self.inst.name)

    @property
    def stats_reset(self) -> float:
        return max(self.model.doc.stats_reset, self.instance_start)

    # -- 会话与锁 ---------------------------------------------------------------

    @functools.cached_property
    def self_view(self) -> SessionView:
        """GRMP 自己执行这条脚本的连接(中间件用小连接池,4 条长连接轮流用)。"""
        idn = self.model.identity
        slot = int(noise.unit("grmp-slot", math.floor(self.t)) * 4)
        since = self.instance_start + 300 + slot * 0.4
        return SessionView(key="self", kind="self", instance=self.inst.name, pid=thread_id("grmp", self.inst.name, slot),
                           lwtid=lw_thread_id("grmp", self.inst.name, slot), app=idn.grmp_app, user=idn.grmp_user,
                           db=self.db, client_addr=idn.grmp_client, client_port=40000 + slot * 7 + 3,
                           backend_start=since, state="active", query=self.script_sql.strip(), sql_id=0,
                           query_start=self.t - 0.0021, state_change=self.t - 0.0021, xact_start=self.t - 0.0021,
                           wait=CPU, mem_mb=6.3)

    @functools.cached_property
    def sessions(self) -> List[SessionView]:
        """此刻本实例的全部会话(含家族模块补的会话与 GRMP 自己这一条)。"""
        return self.sessions_at(self.t) + [self.self_view]

    def sessions_at(self, t: float) -> List[SessionView]:
        """任一时刻本实例的全部会话(不含 GRMP 自己)。"""
        return self.model.activity.at(self.inst.name, t) + _extra_sessions(self.model, self.inst.name, t)

    def active_sessions_at(self, t: float) -> List[SessionView]:
        """采样口径:只含活跃会话(gs_asp 只采活跃的)。"""
        extra = [v for v in _extra_sessions(self.model, self.inst.name, t) if v.active]
        return self.model.activity.active_at(self.inst.name, t) + extra

    @functools.cached_property
    def locks(self) -> LockGraph:
        return LockGraph(rows_for(self.sessions, self.model.sql_kinds))

    def lock_graph_at(self, t: float) -> LockGraph:
        """历史时刻的锁图:在执行的、事务里(含事务内空闲的持锁者)、持锁的会话都在,采样口径只决定谁进 gs_asp。
        不构造连接池的空闲槽(它们不在事务里、不持锁,阻塞边与用全部会话建完全相同);按 (实例, 时刻) 缓存在模型上。"""
        if t == self.t:
            return self.locks
        return self.model.lock_graph(self.inst.name, t)

    def session_by_pid(self, pid: int) -> Optional[SessionView]:
        return next((s for s in self.sessions if s.pid == int(pid)), None)

    # -- SQL 负载 ---------------------------------------------------------------

    @property
    def sqls(self) -> Tuple[load.Sql, ...]:
        return self.model.workload.on(self.inst.name)

    def sql_by_id(self, sql_id: int) -> Optional[load.Sql]:
        return self.model.workload.by_id(int(sql_id)) if sql_id else None

    def executions(self, origin: float, t: float) -> List[history.StmtRecord]:
        """(origin, t] 内执行完的明确会话步骤与作业运行(逐次执行的语句,不论快慢)。一次调用内缓存。"""
        key = (origin, t)
        cache = self.__dict__.setdefault("_exec_cache", {})
        if key not in cache:
            cache[key] = history.actor_records(self.model.actors, self.model.workload, self.inst.name, origin,
                                               t + 1e-9, 0.0, self.model.sql_text)
        return cache[key]

    def _exec_sum(self, key: str, origin: float, t: float, sql_id: Optional[int] = None, db: Optional[str] = None) -> float:
        """sql_id 给了是语句级(过程外壳的 CALL 也算);不给是库级:跳过外壳只算内层,同一段时间不重复计(model/job_body.py)。"""
        total = 0.0
        for rec in self.executions(origin, t):
            if sql_id is None and job_body.is_shell(rec):
                continue
            if (sql_id is None or rec.sql_id == sql_id) and (db is None or rec.db == db):
                total += history.record_value(rec, key, self.model.workload)
        return total

    def sql_cum(self, sql: load.Sql, key: str, t: Optional[float] = None) -> float:
        """语句级累计值(dbe_perf.statement 口径,自实例启动,随重启清零):负载积分 + 已执行完的明确会话步骤与作业运行。"""
        tt = self.t if t is None else t
        return self.model.workload.cum(sql, key, self.instance_start, tt) + self._exec_sum(key, self.instance_start, tt, sql.id)

    def sql_window(self, sql: load.Sql, key: str, a: float, b: float) -> float:
        return self.sql_cum(sql, key, b) - self.sql_cum(sql, key, a)

    def db_cum(self, key: str, db: Optional[str] = None, t: Optional[float] = None) -> float:
        """库级累计(pg_stat_database 口径,自统计重置):各 SQL 之和(含执行完的明确会话步骤与作业)。db 为 None 时全实例。"""
        tt = self.t if t is None else t
        load_part = sum(self.model.workload.cum(s, key, self.stats_reset, tt) for s in self.sqls if db is None or s.db == db)
        return load_part + self._exec_sum(key, self.stats_reset, tt, db=db)

    def sql_cpu_cores(self, t: Optional[float] = None) -> float:
        tt = self.t if t is None else t
        return sum(s.rate(tt) * s.per_call(tt, "cpu_ms") / 1000.0 for s in self._host_cpu_sqls())

    def _host_cpu_sqls(self) -> Sequence:
        """算主机忙核数的 SQL:扩展 nested_host_cpu 打开时去掉 nested_in 的(它的 CPU 已含在外层语句里,与时间模型同一口径);
        没开时照旧全部 SQL。"""
        if not replay_ext.on(self, "nested_host_cpu"):
            return self.sqls
        return aggregates.top_level(self.sqls)

    def actor_cpu_cores(self, t: Optional[float] = None) -> float:
        """人群、明确会话、作业此刻在 CPU 上的核数(与时间模型 CPU_TIME 同一口径,aggregates.actor_cpu_cores)。"""
        return self.model.actor_cpu_cores(self.inst.name, self.t if t is None else t)

    def actor_cpu_seconds(self, a: float, b: float) -> float:
        """[a, b) 内人群、明确会话、作业在 CPU 上的秒数(同一口径的区间积分)。"""
        return aggregates.actor_cpu_seconds(self.model.actors, self.inst.name, a, b, self.model.workload)

    def cpu_busy_cores(self, t: Optional[float] = None) -> float:
        """此刻在忙的核数:SQL 负载的 CPU 并发 + 人群 / 明确会话 / 作业的 CPU 份额 + 后台(世界给了 host.cpu_pct 就按它)。
        与时间模型的 CPU_TIME 同一口径,平台主机 CPU 曲线与 env.os_runtime 都从这里取。"""
        tt = self.t if t is None else t
        return self.im.cpu_busy_cores(tt, self.sql_cpu_cores(tt) + self.actor_cpu_cores(tt))

    # -- 共用汇总(model/aggregates.py)-------------------------------------------

    def table_counters(self, qualified: str, t: Optional[float] = None) -> Dict[str, float]:
        """按表累计计数(pg_stat_all_tables / pg_statio 口径,自统计重置)。"""
        tt = self.t if t is None else t
        return dropped_scans.minus_dropped(self, qualified, tt, self._raw_table_counters(qualified, tt))

    def _raw_table_counters(self, qualified: str, t: float) -> Dict[str, float]:
        """负载积分 + 逐次执行,不扣已删索引(活死元组、改动行数这类只看 n_tup_* 的计算用它,省一次选索引)。"""
        base = aggregates.table_counters(self.model.workload, self.inst.name, qualified, self.stats_reset, t)
        extra = aggregates.exec_table_counters(self.model.workload, self.executions(self.stats_reset, t), qualified)
        return {k: base[k] + extra.get(k, 0.0) for k in base}

    def table_stat(self, qualified: str, t: Optional[float] = None) -> tablestats.TableStat:
        """表级统计统一口径(pg_stat_user_tables / pg_class):活死元组、last_*、次数、reltuples / relpages、表计数器。"""
        tt = self.t if t is None else t
        key = (qualified.lower(), tt)
        cache = self.__dict__.setdefault("_table_stat_cache", {})
        if key in cache:
            return cache[key]
        table = self.model.catalog.require_table(qualified)
        ts = tablestats.table_stat(table, self.model.table_stats[table.qualified], tt, self.stats_reset,
                                   self.is_standby, lambda x: self._raw_table_counters(table.qualified, x))
        ts = dataclasses.replace(ts, counters=dropped_scans.minus_dropped(self, table.qualified, tt, ts.counters))
        if not dropped_scans.busy(self):              # 扣已删索引的计算中途(规划器回调)算出的不缓存,见 dropped_scans
            cache[key] = ts
        return ts

    def wait_totals(self, t: Optional[float] = None) -> Dict[str, aggregates.WaitTotal]:
        """各等待事件自实例启动的次数与总时长(微秒)。"""
        tt = self.t if t is None else t
        return aggregates.wait_totals(self.model.workload, self.model.actors, self.inst.name,
                                      self.model.doc.section("wait_map") or {}, self.instance_start, tt)

    def time_model(self, t: Optional[float] = None) -> Dict[str, float]:
        """时间模型各项自实例启动的累计(微秒)。"""
        tt = self.t if t is None else t
        return aggregates.time_model(self.model.workload, self.model.actors, self.inst.name, self.instance_start, tt,
                                     self.model.time_shares)

    def db_stat(self, db: str, t: Optional[float] = None) -> Dict[str, float]:
        """pg_stat_database 一行(自统计重置)。回滚、死锁、临时文件、冲突记在业务库上,postgres 库只有监控的那点量。"""
        tt = self.t if t is None else t
        tables = self.model.catalog.tables_in(db)
        cnt = [self.table_counters(tb.qualified, tt) for tb in tables]
        tsum = lambda k: sum(c[k] for c in cnt)
        business = db == self.model.catalog.default_db and not self.is_standby      # 备库上没有业务事务
        commits = self.db_cum("commits", db, tt)
        return {"numbackends": sum(1 for v in self.sessions if v.db == db and v.kind != "background"),
                "xact_commit": commits, "xact_rollback": self.im.rollback.value(tt) if business else 0.0,
                "blks_read": self.db_cum("blks_read", db, tt), "blks_hit": self.db_cum("blks_hit", db, tt),
                "tup_returned": tsum("seq_tup_read") + tsum("idx_tup_fetch") * 1.04, "tup_fetched": tsum("idx_tup_fetch"),
                "tup_inserted": tsum("n_tup_ins"), "tup_updated": tsum("n_tup_upd"), "tup_deleted": tsum("n_tup_del"),
                # 恢复冲突:pg_stat_database_conflicts 各分项之和(model/wl_world.py;没写分项时即 counters.conflicts_per_h)
                "conflicts": wl_world.conflicts_total(self.model, self.inst.name, db, tt, self.stats_reset, self.is_standby),
                "temp_files": self.im.temp_files.value(tt) if business else 0.0,
                "temp_bytes": self.im.temp_files.value(tt) * self.im.temp_bytes_per_file if business else 0.0,
                "deadlocks": self.im.deadlocks.value(tt) if business else 0.0,
                "blk_read_time": self.db_cum("io_ms", db, tt), "blk_write_time": 0.0, "stats_reset": self.stats_reset}

    def bgwriter(self, t: Optional[float] = None) -> Dict[str, float]:
        """pg_stat_bgwriter 一行(自统计重置),health / perf / wdr 各家族同源。"""
        return self.im.bgwriter(self.t if t is None else t)

    # -- 历史 -------------------------------------------------------------------

    @property
    def retention(self) -> history.Retention:
        return self.model.retention

    def asp_times(self, a: float, b: float) -> List[float]:
        return history.asp_times(self.retention, self.model.doc.hour_phase, a, b, self.t)

    def statement_history(self, a: float, b: float, retention_s: Optional[float] = None) -> List[history.StmtRecord]:
        """[a, b) 内结束、此刻可见(保留期内、已结束)的执行历史,按结束时刻排序。
        retention_s 不给按库内保留期(statement_history 表);平台慢 SQL 的保留期更长,由平台模型传入。"""
        keep = self.retention.stmt_retention if retention_s is None else float(retention_s)
        lo = max(a, self.t - keep)
        hi = min(b, self.t)
        if hi <= lo:
            return []
        recs = history.slow_records(self.model.workload, self.inst.name, lo, hi, self.model.doc.hour_phase, self._pick_pid)
        recs += history.actor_records(self.model.actors, self.model.workload, self.inst.name, lo, hi,
                                      self.retention.stmt_threshold_ms, self.model.sql_text)
        recs += relay.deadlock_records(self.model.actors.relays, self.model.actors.explicit_by_id, self.inst.name, lo, hi,
                                       self.retention.stmt_threshold_ms, history._record, self.model.workload,  # noqa: SLF001
                                       self.model.sql_text)   # 接力里报死锁的那几次:只进执行历史,不进累计
        return sorted(recs, key=lambda r: (r.finish, r.pid))

    def _pick_pid(self, sql: load.Sql, start: float, i: int) -> Tuple[int, str]:
        app = pools.find(self.model.apps, sql.app)
        if app is None:
            return thread_id("slow", sql.id, start, i), ""
        n = max(1, app.conns(start))
        slot = pools.slot(app, app.cohorts[0].name, int(noise.unit("slowslot", sql.id, start, i) * n), start)
        return (slot.pid, slot.client_addr) if slot else (thread_id("slow", sql.id, start, i), "")

    def snapshots(self) -> List[history.Snapshot]:
        return history.snapshots(self.retention, self.t, self.model.doc.instance_start)

    def snapshot(self, snap_id: int) -> Optional[history.Snapshot]:
        return next((s for s in self.snapshots() if s.id == int(snap_id)), None)

    # -- 参数与身份 ---------------------------------------------------------------

    def param(self, name: str, default: Optional[str] = None) -> Optional[str]:
        return self.model.identity.param(name, self.t, default, self.inst.name)

    def params(self) -> Dict[str, str]:
        return self.model.identity.params_at(self.t, self.inst.name)

    @property
    def is_standby(self) -> bool:
        return self.inst.is_standby
