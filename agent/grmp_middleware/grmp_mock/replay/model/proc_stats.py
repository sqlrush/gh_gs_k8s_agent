"""过程级统计(pg_stat_user_functions 口径):调用次数、总耗时、自身耗时,自统计重置起累计,只增不减。

来源(见 model/proc_world.py 的写法,几种相加):
  - call_sql:st.sql_window(这条 CALL, 起算, t) —— 负载积分 + 执行完的作业 / 明确会话步骤,与 Top SQL 同一口径;
    执行完的那几次按「连续部分」给子过程分摊(有 share 时与逐次计算等价),正在跑的按进度;
  - runs:世界里直接写的离散执行,结束时 +1;
  - invoked_by:函数在 SQL 里被调用,次数 = 该 SQL 的执行次数 × per_exec;
  - called_by:嵌套调用,随父过程的执行累计;父过程运行中按进度累计(父过程自己结束时才 +1);
  - 库内定时作业(scheduled_jobs)的 what 调到本过程的:每次成功跑完 +1(出错退出的不计,PL 函数出错时
    pgstat_end_function_usage 走不到,待核实)。
自身耗时 = 总耗时 - 子过程耗时;runs 写了 self 的以它为准。
统计按库、按实例各记一份(过程跑在哪个实例就记在哪个实例的业务库里);备库上没有调用就没有行。
只在 track_functions 为 pl / all 时累计(实例级参数 + 本库的库级覆盖):从统计重置或参数打开的那一刻起算,
参数关掉之后计数停在关掉那一刻(已有的行留着)。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from . import env_jobs, history
from .proc_world import CalledBy, Proc, Procedures

_TRACK_ON = ("pl", "all")


@dataclass(frozen=True)
class ProcStat:
    calls: float
    total_ms: float
    self_ms: float


@dataclass(frozen=True)
class _Span:
    """父过程的一次执行:完成的(done=True)给出时长与自身耗时;进行中的给出进度。"""
    ms: float
    self_ms: Optional[float]
    progress: float = 1.0
    done: bool = True


@dataclass(frozen=True)
class _Own:
    calls: float
    total_ms: float
    cont_calls: float            # 连续口径(负载积分)的部分:子过程按比例分摊
    cont_ms: float
    spans: Tuple[_Span, ...]     # 离散执行(完成的 + 进行中的)


def _cum(st, sql_id: int, key: str, origin: float, t: float) -> float:
    """某条 SQL 在 (origin, t] 的增量,与 Top SQL 同口径(st.sql_window:负载积分 + 执行完的作业 / 明确会话步骤)。
    SQL 不在本实例的负载里时只算本实例的执行记录。"""
    if not sql_id:
        return 0.0
    sql = st.sql_by_id(sql_id)
    if sql is not None and sql.instance == st.inst.name:
        return st.sql_window(sql, key, origin, t)
    return sum(history.record_value(r, key, st.model.workload) for r in st.executions(origin, t) if r.sql_id == sql_id)


def _running_spans(st, sql_id: int, t: float) -> List[_Span]:
    """此刻正在执行这条 SQL 的作业与明确会话步骤(结束时刻已知的才算得出进度)。"""
    out: List[_Span] = []
    actors = st.model.actors
    for job in actors.jobs:
        if job.instance != st.inst.name or job.sql_id != sql_id:
            continue
        for _i, s, e in job.runs_between(t - 1, t):
            if s <= t < e:
                out.append(_Span(ms=(e - s) * 1000.0, self_ms=None, progress=(t - s) / (e - s), done=False))
    for exp in actors.explicit:
        if exp.instance != st.inst.name:
            continue
        for step in exp.steps:
            if step.sql_id == sql_id and step.at <= t and step.end is not None and t < step.end:
                out.append(_Span(ms=(step.end - step.at) * 1000.0, self_ms=None,
                                 progress=(t - step.at) / (step.end - step.at), done=False))
    return out


class StatsEngine:
    """一次调用内用:State + 编译好的 procedures。结果按过程缓存。"""

    def __init__(self, st, procs: Procedures, t: Optional[float] = None, origin: Optional[float] = None):
        self._st = st
        self._procs = procs
        self._t = st.t if t is None else t
        self._origin = st.stats_reset if origin is None else origin
        self._jobs: Optional[List[env_jobs.JobDef]] = None
        self._own_cache: Dict[str, _Own] = {}
        self._stat_cache: Dict[str, ProcStat] = {}
        self._inside: Dict[str, float] = {}      # 子过程 → 落在父过程已完成部分里的耗时(父过程自身耗时要扣掉的)

    # -- 自己这一层的来源 -------------------------------------------------------

    def _own(self, proc: Proc, guard: Tuple[str, ...] = ()) -> _Own:
        key = proc.qualified
        if key in self._own_cache:
            return self._own_cache[key]
        st, t, origin = self._st, self._t, self._origin
        cont_calls = cont_ms = 0.0
        spans: List[_Span] = []
        if proc.instance == st.inst.name:
            if proc.call_sql:
                cont_calls += _cum(st, proc.call_sql, "calls", origin, t)
                cont_ms += _cum(st, proc.call_sql, "ms", origin, t)
                spans.extend(_running_spans(st, proc.call_sql, t))
            spans.extend(self._run_spans(proc))
            spans.extend(self._job_spans(proc))
            for inv in proc.invoked_by:
                n = _cum(st, inv.sql_id, "calls", origin, t) * inv.per_exec
                ms = n * inv.ms + (inv.factor * _cum(st, inv.ms_from, "ms", origin, t) if inv.ms_from else 0.0)
                cont_calls, cont_ms = cont_calls + n, cont_ms + ms
        if proc.called_by is not None and proc.qualified not in guard:
            c_calls, c_ms = self._from_parent(proc, proc.called_by, guard + (proc.qualified,))
            cont_calls, cont_ms = cont_calls + c_calls, cont_ms + c_ms
        done = [s for s in spans if s.done]
        own = _Own(calls=cont_calls + len(done), total_ms=cont_ms + sum(s.ms for s in done),
                   cont_calls=cont_calls, cont_ms=cont_ms, spans=tuple(spans))
        self._own_cache[key] = own
        return own

    def _run_spans(self, proc: Proc) -> List[_Span]:
        out = []
        for r in proc.runs:
            if self._origin < r.end <= self._t:
                out.append(_Span(ms=r.ms, self_ms=r.self_ms))
            elif r.start <= self._t < r.end and r.start >= self._origin:
                out.append(_Span(ms=r.ms, self_ms=r.self_ms, progress=(self._t - r.start) / (r.end - r.start),
                                 done=False))
        return out

    def _job_spans(self, proc: Proc) -> List[_Span]:
        """库内定时作业调本过程的各次运行:成功跑完的计一次,正在跑的按进度给子过程累计。"""
        if self._jobs is None:
            self._jobs = env_jobs.jobs(self._st.model.doc)
        pat = re.compile(r"(^|[\s;])(call\s+)?%s\s*(\(|;|$)" % re.escape(proc.qualified.lower()))
        out: List[_Span] = []
        for job in self._jobs:
            if job.db != proc.db or not pat.search(job.what.strip().lower()):
                continue
            for i in range(job.index_at(self._origin) - 1, job.index_at(self._t) + 1):
                r = job.run(i)
                if r.start < job.since:
                    continue
                if self._origin < r.end <= self._t and r.ok:
                    out.append(_Span(ms=(r.end - r.start) * 1000.0, self_ms=None))
                elif job.enabled and max(r.start, self._origin) <= self._t < r.end and r.start >= self._origin:
                    out.append(_Span(ms=(r.end - r.start) * 1000.0, self_ms=None,
                                     progress=(self._t - r.start) / (r.end - r.start), done=False))
        return out

    def _from_parent(self, child: Proc, link: CalledBy, guard: Tuple[str, ...]) -> Tuple[float, float]:
        """子过程随父过程累计:连续部分按比例;父过程每完成一次 +per_call 次;父过程进行中按进度。

        进行中那部分只进子过程,不从父过程的自身耗时里扣(父过程这次还没计入),父过程的自身耗时因此不会倒退。"""
        parent = self._procs.by_name(link.proc)
        if parent is None:
            return 0.0, 0.0
        pown = self._own(parent, guard)
        shareless = max(1, sum(1 for c in self._procs.children_of(parent) if c.called_by.share is None))
        calls = pown.cont_calls * link.per_call
        inside = pown.cont_ms * (link.share or 0.0)
        running = 0.0
        for sp in pown.spans:
            child_ms = self._child_ms(sp, link, shareless)
            if sp.done:
                calls += link.per_call
                inside += child_ms
            else:
                calls += math.floor(link.per_call * sp.progress)
                running += child_ms * sp.progress
        self._inside[child.qualified] = inside
        return calls, inside + running

    @staticmethod
    def _child_ms(sp: _Span, link: CalledBy, shareless: int) -> float:
        if link.share is not None:
            return sp.ms * link.share
        if sp.self_ms is not None:
            return max(0.0, sp.ms - sp.self_ms) / shareless
        return 0.0

    # -- 对外 -------------------------------------------------------------------

    def stat(self, proc: Proc) -> ProcStat:
        key = proc.qualified
        if key not in self._stat_cache:
            own = self._own(proc)
            children = [c for c in self._procs.children_of(proc) if c.qualified != key]
            for c in children:
                self._own(c)                                  # 填好 self._inside
            self_ms = own.total_ms - sum(self._inside.get(c.qualified, 0.0) for c in children)
            explicit_self = [s for s in own.spans if s.done and s.self_ms is not None]
            if explicit_self and not children:
                self_ms = own.total_ms - sum(s.ms - s.self_ms for s in explicit_self)
            self._stat_cache[key] = ProcStat(calls=own.calls, total_ms=own.total_ms, self_ms=max(0.0, self_ms))
        return self._stat_cache[key]

    def rows(self, db: str) -> List[Tuple[Proc, ProcStat]]:
        """本库里有调用记录(calls ≥ 1)的过程,按 OID 排(视图本身无序)。"""
        out = []
        for p in sorted(self._procs.in_db(db, self._t), key=lambda x: x.oid):
            s = self.stat(p)
            if math.floor(s.calls + 1e-6) >= 1:          # 视图里只有调用完成过的函数
                out.append((p, s))
        return out


def _track_value(st, db: str, at: float) -> str:
    """at 时刻本库会话的 track_functions:实例级现值,本库的库级覆盖(不分账号的那条)优先。"""
    ident = st.model.identity
    val = ident.param("track_functions", at, "none") or "none"
    for ch in ident.overrides_at(at):
        if ch.name == "track_functions" and ch.db == db and not ch.role:
            val = ch.value
    return str(val).strip().lower()


def tracking_window(st, db: str) -> Optional[Tuple[float, float]]:
    """(起算, 截止):从统计重置或最后一次打开起,到此刻或关掉的那一刻;统计重置以来一直关着返回 None。"""
    origin = st.stats_reset
    marks = sorted({c.at for c in st.model.identity.changes
                    if c.name == "track_functions" and origin < c.at <= st.t and c.scope in ("instance", "database")})
    on = _track_value(st, db, origin) in _TRACK_ON
    start: Optional[float] = origin if on else None
    stop: Optional[float] = None
    for at in marks:
        now_on = _track_value(st, db, at) in _TRACK_ON
        if now_on and not on:
            start, stop = at, None
        elif on and not now_on:
            stop = at
        on = now_on
    if start is None:
        return None
    return start, (st.t if on else (stop if stop is not None else st.t))


def stats_rows(st, procs: Procedures, db: str) -> Sequence[Tuple[Proc, ProcStat]]:
    win = tracking_window(st, db)
    if win is None:
        return []
    origin, until = win
    return StatsEngine(st, procs, t=until, origin=origin).rows(db)
