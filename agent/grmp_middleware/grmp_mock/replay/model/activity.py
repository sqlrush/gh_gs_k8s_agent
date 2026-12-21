"""某一时刻某个实例上的全部会话(pg_stat_activity 的一行一会话)。

组成:连接池的连接(空闲或在执行普通业务 SQL)+ 人群 + 明确会话 + 定时作业 + 后台线程。
普通业务的活跃会话数 = 该应用各 SQL 的并发(每秒次数 × 单次秒数)之和,按秒取确定性的整数,
从该应用未被人群占用的连接里确定性地挑出来;所以同一秒反复查结果一样,不同秒有自然起伏,
且与 Top SQL、WDR 里的负载对得上。
"""
from __future__ import annotations

import dataclasses
import math
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .. import noise
from . import crowd_queue, job_body, pools
from . import relay as relay_mod
from .actors import Actors, Crowd, Explicit, Job, Step
from .load import COMPONENTS, Sql, Workload
from .session_types import CPU, IDLE, LockReq, SessionView, Wait, lw_thread_id, thread_id, wait_for_event, client_port
from .session_types import lock_req as make_lock_req

_COMPONENT_EVENT_KEY = {"io_ms": "io", "wal_ms": "wal", "lock_ms": "lock", "lwlock_ms": "lwlock", "sync_ms": "sync",
                        "net_ms": "net"}


def _mix_wait(spec: Mapping[str, object], *parts: object) -> Wait:
    """{mix: {cpu: 0.3, DataFileRead: 0.7}} → 按秒确定性地取一种。"""
    mix = dict(spec.get("mix") or {})
    if not mix:
        return wait_for_event(str(spec.get("event", "none")))
    names = list(mix)
    return wait_for_event(names[noise.choose([float(mix[n]) for n in names], *parts)])


def sql_wait(sql: Sql, t: float, *parts: object) -> Wait:
    """普通业务 SQL 此刻在等什么:按单次耗时的分项比例确定性地抽一种。"""
    keys = list(COMPONENTS)
    weights = [sql.per_call(t, k) for k in keys] + [sql.other_ms(t) * 0.3]
    i = noise.choose(weights, *parts)
    if i >= len(keys) or keys[i] == "cpu_ms":
        return CPU
    return wait_for_event(str(sql.events.get(_COMPONENT_EVENT_KEY[keys[i]], "none")))


def _is_active(v: SessionView) -> bool:
    return v.active


def holds_or_runs(v: SessionView) -> bool:
    """会话可能出现在锁图里:不是空闲,或在事务里,或手里有锁。不在事务里的空闲连接不持有能挡人的锁。"""
    return v.state != "idle" or v.xact_start is not None or bool(v.held)


# 连接池优先复用刚还回来的连接:少数连接扛大部分请求,其余长时间空闲(登录摘要的「空闲最久」不会都是 0 秒)。
# 每条连接的借出偏好 = u⁴ + 1e-6(u 按连接确定),均值 POOL_HOT_MEAN;挑活跃槽、空闲间隔都按它。
# 空闲间隔最长 POOL_IDLE_MAX_S(冷门连接十几分钟没被借出;再久的连接池会按空闲超时回收重建)。
POOL_HOT_MEAN = 0.200001
POOL_IDLE_MAX_S = 900.0


def pool_hot(app: pools.App, cohort: str, j: int) -> float:
    return noise.unit("hot", app.instance, app.name, cohort, j) ** 4 + 1e-6


class Activity:
    """会话的组装器。依赖都在构造时给定,本身不保存随时间变化的状态。"""

    def __init__(self, apps: Sequence[pools.App], actors: Actors, workload: Workload, sql_text):
        self._apps = tuple(apps)
        self._actors = actors
        self._load = workload
        self._sql_text = sql_text            # sql id → 正文(找不到给空串)

    # -- 汇总 -----------------------------------------------------------------

    def at(self, instance: str, t: float) -> List[SessionView]:
        taken: Dict[str, Set[Tuple[str, int]]] = {}
        out: List[SessionView] = []
        for crowd in self._actors.crowds:
            if crowd.instance == instance:
                out.extend(self._crowd_views(crowd, t, taken))
        for exp in self._actors.explicit:
            if exp.instance == instance:
                view = self.explicit_view(exp, t)
                if view is not None:
                    out.append(view)
        for job in self._actors.jobs:
            if job.instance == instance:
                view = self._job_view(job, t)
                if view is not None:
                    out.append(view)
        for app in self._apps:
            if app.instance == instance:
                out.extend(self._pool_views(app, t, taken.get(app.name, set())))
        out.extend(self._background_views(instance, t))
        return out

    def active_at(self, instance: str, t: float) -> List[SessionView]:
        """只要活跃会话(gs_asp 采样口径):不枚举空闲连接,普通业务的活跃会话只构造被挑中的那几个槽。"""
        return self._select(instance, t, _is_active)

    def lock_relevant_at(self, instance: str, t: float) -> List[SessionView]:
        """建锁图用的会话:在执行的、在事务里的、手里有锁的。连接池的空闲槽不在事务里也不持锁,不构造。"""
        return self._select(instance, t, holds_or_runs)

    def _select(self, instance: str, t: float, keep: Callable[[SessionView], bool]) -> List[SessionView]:
        taken: Dict[str, Set[Tuple[str, int]]] = {}
        out: List[SessionView] = []
        for crowd in self._actors.crowds:
            if crowd.instance == instance:
                out.extend(v for v in self._crowd_views(crowd, t, taken) if keep(v))
        for exp in self._actors.explicit:
            view = self.explicit_view(exp, t) if exp.instance == instance else None
            if view is not None and keep(view):
                out.append(view)
        for job in self._actors.jobs:
            view = self._job_view(job, t) if job.instance == instance else None
            if view is not None and keep(view):
                out.append(view)
        for app in self._apps:
            if app.instance == instance:
                out.extend(self._business_active_views(app, t, taken.get(app.name, set())))
        out.extend(v for v in self._background_views(instance, t) if keep(v))
        return out

    def _candidates(self, app: pools.App, t: float, taken: Set[Tuple[str, int]]) -> List[Tuple[str, int]]:
        out = []
        for c in app.cohorts:
            n = int(c.count.value(t) + pools.EPS)
            out.extend((c.name, j) for j in range(n) if (c.name, j) not in taken)
        return out

    def chosen(self, app: pools.App, t: float, ids: Sequence[Tuple[str, int]]) -> Set[int]:
        """连接池里此刻在执行的槽位下标(ids 是候选槽 (批次, 槽号) 的列表;公开接口,ASP 等按同一套挑槽)。"""
        return self._chosen(app, t, ids)

    def _chosen(self, app: pools.App, t: float, ids: Sequence[Tuple[str, int]]) -> Set[int]:
        """按各连接的借出偏好加权、不放回地挑(log(u) / 权重 取最大的 n 个,确定性)。"""
        sqls = [s for s in self._load.of_app(app.instance, app.name) if s.segments]
        n_active = min(len(ids), self.business_active(app, t)) if sqls else 0
        if not n_active:
            return set()
        r = noise.rng("pick", app.instance, app.name, math.floor(t))
        keys = [math.log(max(r.random(), 1e-300)) / pool_hot(app, c, j) for c, j in ids]
        return set(sorted(range(len(ids)), key=lambda i: (-keys[i], i))[:n_active])

    def _business_active_views(self, app: pools.App, t: float, taken: Set[Tuple[str, int]]) -> List[SessionView]:
        cands = self._candidates(app, t, taken)
        sqls = [s for s in self._load.of_app(app.instance, app.name) if s.segments]
        out = []
        for i in sorted(self._chosen(app, t, cands)):
            cohort, j = cands[i]
            slot = pools.slot(app, cohort, j, t)
            if slot is not None:
                out.append(self._slot_view(app, slot, t, True, sqls))
        return out

    # -- 连接池 ---------------------------------------------------------------

    def business_active(self, app: pools.App, t: float) -> int:
        conc = sum(s.concurrency(t) * s.share(app.name) for s in self._load.of_app(app.instance, app.name))
        return noise.poisson_round(conc, "active", app.instance, app.name, math.floor(t))

    def _pool_views(self, app: pools.App, t: float, taken: Set[Tuple[str, int]]) -> List[SessionView]:
        slots = [s for s in pools.slots_at(app, t) if (s.cohort, s.index) not in taken]
        sqls = [s for s in self._load.of_app(app.instance, app.name) if s.segments]
        active = self._chosen(app, t, [(x.cohort, x.index) for x in slots])
        return [self._slot_view(app, s, t, i in active, sqls) for i, s in enumerate(slots)]

    def _slot_view(self, app: pools.App, slot: pools.Slot, t: float, active: bool, sqls: Sequence[Sql]) -> SessionView:
        base = dict(key=slot.key, kind="pool", instance=app.instance, pid=slot.pid, lwtid=slot.lwtid, app=app.name,
                    user=app.user, db=app.db, client_addr=slot.client_addr, client_port=slot.client_port,
                    backend_start=slot.since)
        if not sqls:
            return SessionView(state="idle", query="", sql_id=0, query_start=None, state_change=slot.since,
                               xact_start=None, wait=IDLE, mem_mb=slot.mem_mb, **base)
        sec = math.floor(t)
        if active:
            sql = sqls[noise.choose([s.concurrency(t) * s.share(app.name) for s in sqls], "asql", slot.key, sec)]
            elapsed = noise.unit("elapsed", slot.key, sec) * sql.per_call(t, "ms") / 1000.0
            qs = t - elapsed
            mem = slot.mem_mb + sql.per_call(t, "mem_mb")
            return SessionView(state="active", query=sql.text, sql_id=sql.id, query_start=qs, state_change=qs,
                               xact_start=qs, wait=sql_wait(sql, t, "await", slot.key, sec), mem_mb=mem, **base)
        sql, last = self._last_use(app, slot, t, sqls)
        return SessionView(state="idle", query=sql.text, sql_id=sql.id, query_start=last, state_change=last,
                           xact_start=None, wait=IDLE, mem_mb=slot.mem_mb, **base)

    def _last_use(self, app: pools.App, slot: pools.Slot, t: float, sqls: Sequence[Sql]) -> Tuple[Sql, float]:
        """空闲连接上一次用完的时刻与那条 SQL:间隔 = 连接数 / 每秒总次数,再按这条连接的借出偏好放缩
        (常用的几条毫秒级,冷门的几十秒到十几分钟)。"""
        rate = sum(s.rate(t) * s.share(app.name) for s in sqls if s.kind != "commit")
        conns = max(1, app.conns(t))
        mean_gap = conns / rate if rate > 0 else 600.0                # 均匀轮换时每条连接的平均间隔
        gap = min(mean_gap * POOL_HOT_MEAN / pool_hot(app, slot.cohort, slot.index), POOL_IDLE_MAX_S)
        sec = math.floor(t / max(1.0, gap))
        last = max(slot.since, t - noise.unit("idle", slot.key, sec) * gap)
        usable = [s for s in sqls if s.kind != "commit"] or list(sqls)
        sql = usable[noise.choose([s.rate(t) * s.share(app.name) for s in usable], "isql", slot.key, sec)]
        return sql, last

    # -- 人群 -----------------------------------------------------------------

    def _crowd_views(self, crowd: Crowd, t: float, taken: Dict[str, Set[Tuple[str, int]]]) -> List[SessionView]:
        n = int(crowd.count.value(t) + pools.EPS)
        out = []
        for j in range(n):
            arrive = pools.rise_time(crowd.count, j + 1, t)
            arrive = crowd.count.points[0][0] if arrive is None else arrive
            view = self._crowd_member(crowd, j, arrive, t, taken)
            if view is not None:
                out.append(view)
        return crowd_queue.apply(crowd.wait, out, t)   # 排在同一行上(wait.behind):队首改成持 tuple 锁、等持有方

    def _crowd_member(self, crowd: Crowd, j: int, arrive: float, t: float, taken) -> Optional[SessionView]:
        start = crowd_request_start(crowd, j, arrive, t)
        csql = crowd.sqls[noise.choose([c.weight for c in crowd.sqls], "csql", crowd.id, j, round(start, 3))]
        ident = self._crowd_identity(crowd, j, arrive, t, taken)      # 连接跟着成员走,轮换请求不换连接
        if ident is None:
            return None
        lock = crowd.wait.get("lock")
        lock_req = None
        if isinstance(lock, dict):
            default = "AccessShareLock" if "relation" in lock else ("ExclusiveLock" if "tuple" in lock else "ShareLock")
            lock_req = make_lock_req({**lock, "mode": csql.mode or lock.get("mode", default)}, default, start)
        wait = wait_for_event(lock_req.locktype) if lock_req else _mix_wait(crowd.wait, crowd.id, j, math.floor(t))
        return SessionView(state=crowd.state, query=self._sql_text(csql.sql_id), sql_id=csql.sql_id, query_start=start,
                           state_change=start, xact_start=start if crowd.xact or lock_req else None, wait=wait,
                           wait_start=start if not wait.on_cpu else None, lock_wait=lock_req,
                           mem_mb=noise.jitter(crowd.mem_mb.value(t), 0.15, "cmem", crowd.id, j), tags={"crowd": crowd.id},
                           **ident)

    def _crowd_identity(self, crowd: Crowd, j: int, start: float, t: float, taken) -> Optional[dict]:
        if crowd.on_pool:
            app_name, _, cohort = crowd.on_pool.partition("/")
            app = pools.find(self._apps, app_name)
            if app is None:
                return None
            cohort = cohort or app.cohorts[0].name
            slot = pools.slot(app, cohort, j, t)
            if slot is None:
                return None
            taken.setdefault(app.name, set()).add((cohort, j))
            return dict(key=slot.key, kind="crowd", instance=crowd.instance, pid=slot.pid, lwtid=slot.lwtid, app=app.name,
                        user=app.user, db=app.db, client_addr=slot.client_addr, client_port=slot.client_port,
                        backend_start=slot.since)
        bucket = round(start, 3)
        return dict(key="crowd:%s:%d" % (crowd.id, j), kind="crowd", instance=crowd.instance,
                    pid=thread_id("crowd", crowd.id, j, bucket), lwtid=lw_thread_id("crowd", crowd.id, j, bucket),
                    app=crowd.app, user=crowd.user, db=crowd.db,
                    client_addr=crowd.client or "%s.%d" % (crowd.subnet, 11 + int(noise.unit("ch", crowd.id, j) * 10)),
                    client_port=client_port("crowd", crowd.id, j, bucket), backend_start=start)

    # -- 明确会话 -------------------------------------------------------------

    def explicit_view(self, exp: Explicit, t: float) -> Optional[SessionView]:
        if t < exp.backend_start or (exp.end is not None and t >= exp.end):
            return None
        in_xact = exp.xact_begin is not None and exp.xact_begin <= t and (exp.xact_end is None or t < exp.xact_end)
        step = next((s for s in reversed(exp.steps) if s.at <= t), None)
        base = dict(key="explicit:%s" % exp.id, kind="explicit", instance=exp.instance, pid=exp.pid,
                    lwtid=lw_thread_id("explicit", exp.id), app=exp.app, user=exp.user, db=exp.db, client_addr=exp.client,
                    client_port=exp.port, backend_start=exp.backend_start, xact_start=exp.xact_begin if in_xact else None,
                    xid=exp.xid if in_xact else None, held=self._held(exp, t, in_xact), tags={"id": exp.id})
        if step is None:
            return SessionView(state="idle", query="", sql_id=0, query_start=None, state_change=exp.backend_start,
                               wait=IDLE, mem_mb=exp.mem_mb, **base)
        text = step.text or self._sql_text(step.sql_id)
        running = step.end is None or t < step.end
        if (step.sql_id or step.text) and running and not step.state:
            return self._relayed(exp, step, t, self._running(exp, step, text, t, base))
        state = step.state or ("idle in transaction" if in_xact else "idle")
        changed = step.end if step.end is not None and step.end <= t else step.at
        last = step
        if not (step.sql_id or step.text):              # 只改状态的一步:query 仍是上一条语句(同真库)
            last = next((s for s in reversed(exp.steps) if s.at <= step.at and (s.sql_id or s.text)), step)
            text = last.text or self._sql_text(last.sql_id)
        return SessionView(state=state, query=text, sql_id=last.sql_id, query_start=last.at if text else None,
                           state_change=changed, wait=IDLE, mem_mb=exp.mem_mb, **base)

    def _running(self, exp: Explicit, step: Step, text: str, t: float, base: dict) -> SessionView:
        lock = step.wait.get("lock") if isinstance(step.wait, dict) else None
        waiting = isinstance(lock, dict) and (step.granted_at is None or t < step.granted_at)
        lock_req = None
        if waiting:
            lock_req = make_lock_req(lock, "AccessExclusiveLock" if "relation" in lock else
                                     ("ExclusiveLock" if "tuple" in lock else "ShareLock"), step.at)
        wait = wait_for_event(lock_req.locktype) if lock_req else _mix_wait(step.wait, exp.id, math.floor(t))
        mem = step.mem_at(t) if step.mem_mb is not None else exp.mem_mb
        return SessionView(state="active", query=text, sql_id=step.sql_id, query_start=step.at, state_change=step.at,
                           wait=wait, wait_start=step.at if not wait.on_cpu else None, lock_wait=lock_req, mem_mb=mem, **base)

    def _relayed(self, exp: Explicit, step: Step, t: float, view: SessionView) -> SessionView:
        """接力等锁(model/relay.py)里的会话:事务按批开始,等锁 / 在跑与持有的锁由接力给出;其余原样。"""
        rel = relay_mod.of_session(self._actors.relays, exp.id)
        fields = rel.view_fields(exp.id, step.at, t) if rel is not None else None
        if not fields:
            return view
        return dataclasses.replace(view, **{**fields, "held": tuple(view.held) + tuple(fields["held"])})

    def _held(self, exp: Explicit, t: float, in_xact: bool) -> Tuple[LockReq, ...]:
        out = []
        for i, lock in enumerate(exp.locks):
            until = exp.lock_until.get(i)
            end = until if until is not None else (exp.xact_end if exp.xact_begin is not None else None)
            if lock.since <= t and (end is None or t < end):
                out.append(lock)
        if in_xact and exp.xid:
            out.append(LockReq("transactionid", "ExclusiveLock", xid_of="explicit:%s" % exp.id, since=exp.xact_begin or 0.0))
        return tuple(out)

    # -- 定时作业与后台线程 -----------------------------------------------------

    def _job_view(self, job: Job, t: float) -> Optional[SessionView]:
        if t < job.backend_start:
            return None
        runs = job.runs_between(t - job.every * 2, t)
        base = dict(key="job:%s" % job.id, kind="job", instance=job.instance, pid=job.pid, lwtid=lw_thread_id("job", job.id),
                    app=job.app, user=job.user, db=job.db, client_addr=job.client, client_port=job.port,
                    backend_start=job.backend_start, sql_id=job.sql_id, query=self._sql_text(job.sql_id),
                    tags={"job": job.id})
        current = next(((i, s, e) for i, s, e in runs if s <= t < e), None)
        if current is not None:
            i, s, _ = current
            sql_id, wait = self._job_running(job, i, s, t)
            if job.per_run:                         # 每次运行是一条新连接:线程号、端口按运行序号变,连接比 CALL 早零点几秒
                base = {**base, "pid": job.pid_of(i), "lwtid": job.lwtid_of(i), "client_port": job.port_of(i),
                        "backend_start": job.connected_at(i, s)}
            return SessionView(state="active", query_start=s, state_change=s, xact_start=s,
                               wait=wait, mem_mb=job.mem_mb, **{**base, "sql_id": sql_id})
        if job.per_run:                             # 跑完就断开:两次运行之间没有这条会话
            return None
        done = [r for r in runs if r[2] <= t]
        if not done:
            return SessionView(state="idle", query_start=None, state_change=job.backend_start, xact_start=None,
                               wait=IDLE, mem_mb=5.0, **{**base, "query": "", "sql_id": 0})
        _, s, e = done[-1]
        return SessionView(state="idle", query_start=s, state_change=e, xact_start=None, wait=IDLE, mem_mb=5.0, **base)

    def _job_running(self, job: Job, i: int, s: float, t: float) -> Tuple[int, Wait]:
        """运行中的作业此刻的 (sql_id, 等待)。带 body 的:query 仍是 CALL,sql_id 与等待取正在执行的那条内层语句。"""
        span = job_body.step_at(job.body, i, s, t) if job.body else None
        if span is None:
            return job.sql_id, _mix_wait(job.wait, job.id, math.floor(t))
        step, lo, _hi = span
        mix = job_body.step_mix(step, self._load.by_id(step.sql_id), lo)
        return step.sql_id, _mix_wait({"mix": mix}, job.id, math.floor(t))

    def _background_views(self, instance: str, t: float) -> List[SessionView]:
        out = []
        for b in self._actors.background:
            if b.instance != instance or t < b.since:
                continue
            wait = wait_for_event(b.wait_event) if b.state == "active" else IDLE
            out.append(SessionView(key="bg:%s" % b.name, kind="background", instance=instance, pid=b.pid,
                                   lwtid=lw_thread_id("bg", instance, b.name), app=b.app, user=b.user, db=b.db,
                                   client_addr="", client_port=-1, backend_start=b.since, state=b.state, query=b.query,
                                   sql_id=0, query_start=b.since if b.query else None, state_change=b.since,
                                   xact_start=None, wait=wait, mem_mb=noise.jitter(9.0, 0.3, "bgm", b.name)))
        return out


def crowd_request_start(crowd: Crowd, j: int, arrive: float, t: float) -> float:
    """人群第 j 个成员此刻这次请求的起点。cycle>0:到达后按成员错开的相位,每 cycle 秒取消重发一次。"""
    if crowd.cycle <= 0:
        return arrive
    edge = arrive + noise.unit("cphase", crowd.id, j) * crowd.cycle
    if t < edge:
        return arrive
    return edge + math.floor((t - edge) / crowd.cycle) * crowd.cycle
