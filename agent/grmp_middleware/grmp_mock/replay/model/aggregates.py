"""几个家族共用的汇总:按表的累计计数、实例级等待事件累计、时间模型。都从 SQL 负载与剧本会话推出来,处处一致。

- 表计数器(pg_stat_all_tables / pg_statio_all_tables 口径,自统计重置):各 SQL 的 tables 一节给单次对表的作用
  (seq_scan、idx_scan、tup_fetched、tup_returned、tup_inserted、tup_updated、tup_deleted),乘速率积分;
  块读写按 SQL 的 blks_read / blks_hit 在它涉及的表之间平分,堆与索引按扫描方式拆。
- 等待事件(自实例启动):SQL 单次耗时的各分项 → 事件(wait_map),加上人群与明确会话正在等的时间(进行中的也计入)。
- 时间模型:DB_TIME = 全部 SQL 耗时 + 人群 / 明确会话的活跃时间;CPU_TIME、DATA_IO_TIME、NET_SEND_TIME 同理。
  EXECUTION / PARSE / PLAN 等按固定比例拆,底数扣掉排队等待(等同步备落盘、等锁),扣掉的部分全算进 EXECUTION_TIME。
  SQL 分段写了 parse_ms / plan_ms / rewrite_ms 的(拼字面量、每次硬解析的语句),那部分执行的 PARSE / PLAN / REWRITE
  按显式值记,不进按比例拆的底数,其余记进 EXECUTION_TIME。固定比例可由世界覆盖:
    time_model: {shares: {PARSE_TIME: 0.0036, PLAN_TIME: 0.0098}}    # 只覆盖写了的项;各项之和不超过 1
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .. import noise
from ..series import Curve
from ..world import WorldDoc, WorldError
from . import crowd_queue, job_body
from .actors import Actors, Crowd, Explicit, Job
from .load import Sql, Workload

TABLE_KEYS = ("seq_scan", "seq_tup_read", "idx_scan", "idx_tup_fetch", "n_tup_ins", "n_tup_upd", "n_tup_del",
              "n_tup_hot_upd", "heap_blks_read", "heap_blks_hit", "idx_blks_read", "idx_blks_hit")
_SQL_TO_TABLE = {"seq_scan": "seq_scan", "tup_returned": "seq_tup_read", "idx_scan": "idx_scan",
                 "tup_fetched": "idx_tup_fetch", "tup_inserted": "n_tup_ins", "tup_updated": "n_tup_upd",
                 "tup_deleted": "n_tup_del"}
_COMPONENT_EVENT = {"io_ms": "io", "wal_ms": "wal", "lock_ms": "lock", "lwlock_ms": "lwlock", "sync_ms": "sync",
                    "net_ms": "net"}


def _table_rate_keys(sql: Sql, table: str) -> Dict[str, float]:
    """这条 SQL 每执行一次对这张表的作用(表计数器口径)。"""
    eff = sql.tables.get(table) or {}
    out: Dict[str, float] = {}
    for k, v in eff.items():
        if k in _SQL_TO_TABLE:
            out[_SQL_TO_TABLE[k]] = out.get(_SQL_TO_TABLE[k], 0.0) + float(v)
        elif k in TABLE_KEYS:
            out[k] = out.get(k, 0.0) + float(v)
    if "n_tup_upd" in out and "n_tup_hot_upd" not in out:
        out["n_tup_hot_upd"] = out["n_tup_upd"] * 0.62
    return out


def _block_split(sql: Sql, table: str) -> Tuple[float, float]:
    """块读 / 命中里归到这张表堆上的比例、索引上的比例。"""
    n = max(1, len(sql.tables))
    eff = sql.tables.get(table) or {}
    idx = 0.28 if eff.get("idx_scan") else 0.0
    return (1.0 - idx) / n, idx / n


def table_counter(workload: Workload, instance: str, table: str, key: str, origin: float, t: float) -> float:
    """某张表某个计数器从 origin 到 t 的累计。"""
    total = 0.0
    for sql in workload.on(instance):
        if table not in sql.tables:
            continue
        if key in ("heap_blks_read", "heap_blks_hit", "idx_blks_read", "idx_blks_hit"):
            heap, idx = _block_split(sql, table)
            src = "blks_read" if key.endswith("read") else "blks_hit"
            share = heap if key.startswith("heap") else idx
            total += workload.cum(sql, src, origin, t) * share
            continue
        per = _table_rate_keys(sql, table).get(key, 0.0)
        if per:
            total += workload.cum(sql, "calls", origin, t) * per
    return total


def table_counters(workload: Workload, instance: str, table: str, origin: float, t: float) -> Dict[str, float]:
    return {k: table_counter(workload, instance, table, k, origin, t) for k in TABLE_KEYS}


@dataclass(frozen=True)
class WaitTotal:
    event: str
    count: float
    time_us: float
    max_us: float


_MIX_UNIT_MS = {"DataFileRead": 0.4, "DataFileWrite": 0.6, "BufFileRead": 0.3, "BufFileWrite": 0.4}


class _Acc:
    """按事件累加次数、时长(秒)与单次最大(秒)。"""

    def __init__(self) -> None:
        self.v: Dict[str, List[float]] = {}

    def add(self, event: str, count: float, secs: float, max_s: float) -> None:
        cur = self.v.setdefault(event, [0.0, 0.0, 0.0])
        cur[0] += count
        cur[1] += secs * 1e6
        cur[2] = max(cur[2], max_s * 1e6)

    def add_mix(self, mix: Mapping[str, Any], secs: float, max_s: float) -> None:
        """混合等待({cpu: 0.3, DataFileRead: 0.7}):按比例把会话秒数分给各事件,cpu 不算等待。"""
        total = sum(float(v) for v in mix.values()) or 1.0
        for ev, share in mix.items():
            if str(ev) in ("cpu", "CPU", "none") or secs <= 0:
                continue
            part = secs * float(share) / total
            unit = _MIX_UNIT_MS.get(str(ev), 0.15) / 1000.0
            self.add(str(ev), part / unit, part, min(max_s, unit * 40))

    def result(self) -> Dict[str, WaitTotal]:
        return {e: WaitTotal(e, v[0], v[1], v[2]) for e, v in self.v.items()}


def arrivals(curve: Curve, origin: float, t: float) -> float:
    """数量曲线在 (origin, t] 内累计涨过的量(人群里先后来过多少人),只增不减。"""
    if t <= origin:
        return 0.0
    marks = [origin] + [x for x in curve.breakpoints() if origin < x < t] + [t]
    total = max(0.0, curve.value(origin)) if curve.points[0][0] >= origin else 0.0
    for a, b in zip(marks, marks[1:]):
        total += max(0.0, curve.value(b) - curve.value(a))
    return total


def top_level(sqls: Iterable[Sql]) -> List[Sql]:
    """去掉嵌在别的语句里执行的 SQL(sqls 写了 nested_in,如 INSERT 的 VALUES 里调的函数中那条 UPDATE):
    它的耗时、等待已经算在外层语句里,实例级的等待事件累计与时间模型不重复计;语句级(Top SQL 等)照常各记各的。"""
    return [s for s in sqls if not s.extra.get("nested_in")]


def _sql_waits(acc: _Acc, workload: Workload, sql: Sql, wait_map: Mapping[str, str], origin: float, t: float) -> None:
    for comp, key in _COMPONENT_EVENT.items():
        ms = workload.cum(sql, comp, origin, t)
        if ms <= 0:
            continue
        event = str(sql.events.get(key, wait_map.get(key, key)))
        count = workload.cum(sql, "w:" + comp, origin, t)
        acc.add(event, count, ms / 1000.0, _max_single_ms(sql, comp, t) / 1000.0)


def _max_single_ms(sql: Sql, comp: str, t: float) -> float:
    """到 t 为止各段里最长的单次等待(约为平均单次的 9 倍),只增不减。"""
    best = 0.0
    for seg in sql.segments:
        if seg.t0 > t or seg.rate <= 0:
            continue
        n = float(seg.per_call.get("w:" + comp, 0.0))
        ms = float(seg.per_call.get(comp, 0.0))
        if n > 0 and ms > 0:
            best = max(best, ms / n * 9.0)
    return best


def _crowd_waits(acc: _Acc, crowd: Crowd, origin: float, t: float) -> None:
    secs = crowd.count.integral(origin, t) if t > origin else 0.0
    if secs <= 0:
        return
    longest = max(0.0, t - crowd.count.points[0][0])
    count = arrivals(crowd.count, origin, t)
    if crowd.cycle > 0:                        # 每个成员每 cycle 秒取消重发一次:每次重发记一次等待,单次不超过一个周期
        longest = min(longest, crowd.cycle)
        count += secs / crowd.cycle
    ev = _crowd_event(crowd)
    if ev and crowd_queue.enabled(crowd.wait):
        _queue_waits(acc, crowd, origin, t, count, longest)
    elif ev:
        acc.add(ev, count, secs, longest)
    elif crowd.wait.get("mix"):
        acc.add_mix(dict(crowd.wait["mix"]), secs, longest)


def _queue_waits(acc: _Acc, crowd: Crowd, origin: float, t: float, count: float, longest: float) -> None:
    """排在同一行上的人群:队首那一份记在 behind 的锁(事务号)上,其余记在 tuple 上。
    每次请求先排 tuple(来时队空的除外)、轮到队首再等事务号;不轮换时只有第一个到的当过队首。"""
    if crowd_queue.holder_mode(crowd.wait):
        _holder_waits(acc, crowd, origin, t, count, longest)
        return
    head_s, queue_s = crowd_queue.split_seconds(crowd.count, origin, t)
    first = min(1.0, arrivals(crowd.count, origin, t))
    head_n = first + (head_s / crowd.cycle if crowd.cycle > 0 else 0.0)
    if head_s > 0:
        acc.add("transactionid", head_n, head_s, longest)
    if queue_s > 0:
        acc.add("tuple", max(0.0, count - first), queue_s, longest)


def _holder_waits(acc: _Acc, crowd: Crowd, origin: float, t: float, count: float, longest: float) -> None:
    """持行者也在人群里(扩展 crowd_queue_holder):持行者那一份记在它的 event 上(CPU 不记),等它事务号的那一个记在事务号上,
    其余记在 tuple 上;与 crowd_queue._apply_holder 给出的此刻会话同一口径。"""
    hold_s, head_s, queue_s = crowd_queue.split_seconds_holder(crowd.count, origin, t)
    arr = arrivals(crowd.count, origin, t)
    per = (lambda s: s / crowd.cycle) if crowd.cycle > 0 else (lambda s: 0.0)
    first, second = min(1.0, arr), min(1.0, max(0.0, arr - 1.0))
    event = str(crowd.wait[crowd_queue.KEY].get("event", "none"))
    if hold_s > 0 and event not in ("none", "cpu", "CPU", ""):
        acc.add(event, first + per(hold_s), hold_s, longest)
    if head_s > 0:
        acc.add("transactionid", second + per(head_s), head_s, longest)
    if queue_s > 0:
        acc.add("tuple", max(0.0, count - first - second), queue_s, longest)


def _crowd_event(crowd: Crowd) -> Optional[str]:
    lock = crowd.wait.get("lock")
    if isinstance(lock, dict):
        return "relation" if "relation" in lock else ("tuple" if "tuple" in lock else "transactionid")
    ev = crowd.wait.get("event")
    return str(ev) if ev and ev not in ("cpu", "none") else None


def _explicit_waits(acc: _Acc, exp: Explicit, origin: float, t: float) -> None:
    for st in exp.steps:
        if not isinstance(st.wait, dict) or not st.wait or st.shell:      # 过程外壳的等待在内层 SQL 负载里
            continue
        lock = st.wait.get("lock")
        end = st.granted_at if (isinstance(lock, dict) and st.granted_at is not None) else st.end
        lo, hi = max(origin, st.at), min(t, end if end is not None else t)
        if hi <= lo:
            continue
        single = (end if end is not None else t) - st.at
        if isinstance(lock, dict):
            ev = "relation" if "relation" in lock else ("tuple" if "tuple" in lock else "transactionid")
            acc.add(ev, 1, hi - lo, single)
        elif st.wait.get("mix"):
            acc.add_mix(dict(st.wait["mix"]), hi - lo, single)


def _job_waits(acc: _Acc, job: Job, origin: float, t: float, workload: Optional[Workload] = None) -> None:
    if job.body and workload is not None:                  # 带 body 的作业:按正在执行的内层语句逐步累计
        for step_mix, secs, whole in job_body.mix_segments(job, workload, origin, t):
            acc.add_mix(step_mix, secs, whole)
        return
    mix = dict(job.wait.get("mix") or {})
    if not mix and job.wait.get("event"):
        mix = {str(job.wait["event"]): 1.0}
    if not mix:
        return
    for _i, s, e in job.runs_between(origin, t):
        lo, hi = max(origin, s), min(t, e)
        if hi > lo:
            acc.add_mix(mix, hi - lo, e - s)


def wait_totals(workload: Workload, actors: Actors, instance: str, wait_map: Mapping[str, str],
                origin: float, t: float) -> Dict[str, WaitTotal]:
    """各等待事件从 origin 到 t 的次数与总时长(微秒)。边等边累计:进行中的等待按已等的时长计入,次数只增不减。"""
    acc = _Acc()
    for sql in top_level(workload.on(instance)):
        _sql_waits(acc, workload, sql, wait_map, origin, t)
    for crowd in actors.crowds:
        if crowd.instance == instance:
            _crowd_waits(acc, crowd, origin, t)
    for exp in actors.explicit:
        if exp.instance == instance:
            _explicit_waits(acc, exp, origin, t)
    for job in actors.jobs:
        if job.instance == instance:
            _job_waits(acc, job, origin, t, workload)
    return acc.result()


TIME_MODEL = ("DB_TIME", "CPU_TIME", "EXECUTION_TIME", "PARSE_TIME", "PLAN_TIME", "REWRITE_TIME",
              "PL_EXECUTION_TIME", "PL_COMPILATION_TIME", "NET_SEND_TIME", "DATA_IO_TIME")


def _active_seconds(actors: Actors, instance: str, origin: float, t: float,
                    workload: Optional[Workload] = None) -> Tuple[float, float]:
    """人群、明确会话与作业在 [origin, t) 内的活跃秒数、其中在 CPU 上的秒数。
    带 body 的作业每段时间只算一次(顶层 CALL 与内层不重复),CPU 按正在执行的内层语句的比例。"""
    active = cpu = 0.0
    for crowd in actors.crowds:
        if crowd.instance == instance and crowd.state == "active":
            secs = crowd.count.integral(origin, t)
            active += secs
            mix = dict(crowd.wait.get("mix") or {})
            if not crowd.wait.get("lock") and not crowd.wait.get("event"):
                total = sum(float(v) for v in mix.values()) or 1.0
                cpu += secs * (float(mix.get("cpu", 1.0 if not mix else 0.0)) / total)
    for exp in actors.explicit:
        if exp.instance != instance:
            continue
        for st in exp.steps:
            if not (st.sql_id or st.text) or st.state or st.shell:      # 过程外壳:时间已在内层 SQL 负载里
                continue
            lo, hi = max(origin, st.at), min(t, st.end if st.end is not None else t)
            if hi > lo:
                active += hi - lo
                if not (isinstance(st.wait, dict) and st.wait.get("lock")):
                    cpu += (hi - lo) * EXPLICIT_CPU_SHARE
    for job in actors.jobs:
        if job.instance != instance:
            continue
        if job.body and workload is not None:
            secs, cpu_s, _io = job_body.time_split(job, workload, origin, t)
            active, cpu = active + secs, cpu + cpu_s
            continue
        cpu_share = _share_of(dict(job.wait.get("mix") or {}))
        for _i, s, e in job.runs_between(origin, t):
            lo, hi = max(origin, s), min(t, e)
            if hi > lo:
                active += hi - lo
                cpu += (hi - lo) * cpu_share
    return active, cpu


# -- 人群、明确会话、作业的 CPU:时间模型与主机忙核数共用这一口径 -----------------------------------------
# _active_seconds 是唯一的口径(人群按 wait mix 的 cpu 份额、明确会话非外壳非等锁的活跃步骤按 EXPLICIT_CPU_SHARE、
# 作业按 wait mix 的 cpu 份额,带 body 的按 job_body.time_split)。两个入口:
#   actor_cpu_seconds(…, a, b):[a, b) 内在 CPU 上的秒数(时间模型的 CPU_TIME、env.os_runtime 的累计 CPU 时间);
#   actor_cpu_cores(…, t):t 时刻在 CPU 上的核数(主机忙核数 State.cpu_busy_cores → 平台 CPU 曲线、LOAD)
#     = 同一个函数在 [t, t + INSTANT_S) 上的平均,口径不会分叉。
EXPLICIT_CPU_SHARE = 0.4
INSTANT_S = 1e-3


def actor_cpu_seconds(actors: Actors, instance: str, origin: float, t: float,
                      workload: Optional[Workload] = None) -> float:
    return _active_seconds(actors, instance, origin, t, workload)[1] if t > origin else 0.0


def actor_cpu_cores(actors: Actors, instance: str, t: float, workload: Optional[Workload] = None) -> float:
    return actor_cpu_seconds(actors, instance, t, t + INSTANT_S, workload) / INSTANT_S


def _share_of(mix: Mapping[str, float]) -> float:
    total = sum(float(v) for v in mix.values()) or 1.0
    return float(mix.get("cpu", 1.0 if not mix else 0.0)) / total


def actor_cpu_peak(actors: Actors, instance: str) -> float:
    """人群、明确会话、作业同时在 CPU 上的核数的上界(收窄 os_runtime 时间扭曲幅度用,不必精确,只要不低估):
    人群按人数曲线的最大值,明确会话每个最多一步,作业每个最多一次运行(带 body 的按全在 CPU 上)。"""
    out = 0.0
    for crowd in actors.crowds:
        if crowd.instance == instance and crowd.state == "active" and not crowd.wait.get("lock") \
                and not crowd.wait.get("event"):
            out += max((v for _x, v in crowd.count.points), default=0.0) * _share_of(dict(crowd.wait.get("mix") or {}))
    out += EXPLICIT_CPU_SHARE * sum(1 for e in actors.explicit if e.instance == instance)
    for job in actors.jobs:
        if job.instance == instance:
            out += 1.0 if job.body else _share_of(dict(job.wait.get("mix") or {}))
    return out


# 时间模型里按比例拆的几项:占「DB_TIME − 排队等待」的比例;排队等待全部加回 EXECUTION_TIME(等待发生在语句执行当中)
SPLIT_SHARES = {"EXECUTION_TIME": 0.931, "PARSE_TIME": 0.0062, "PLAN_TIME": 0.0218, "REWRITE_TIME": 0.0011,
                "PL_EXECUTION_TIME": 0.0004, "PL_COMPILATION_TIME": 0.00002}
QUEUED_SQL_KEYS = ("sync_ms", "lock_ms")   # SQL 单次里等同步备落盘、等行锁的部分:排队,不是解析 / 计划
EXPLICIT_SPLIT = {"PARSE_TIME": "parse_ms", "PLAN_TIME": "plan_ms", "REWRITE_TIME": "rewrite_ms"}


def split_shares(doc: WorldDoc) -> Dict[str, float]:
    """按比例拆的各项比例:SPLIT_SHARES 叠上世界的 time_model.shares(只认这几项,非负,合计不超过 1)。"""
    given = (doc.section("time_model") or {}).get("shares") or {}
    if not isinstance(given, dict):
        raise WorldError("time_model.shares 要写成「项: 比例」的映射")
    bad = sorted(str(k) for k in given if k not in SPLIT_SHARES)
    if bad:
        raise WorldError("time_model.shares 只能写 %s:%s" % ("、".join(SPLIT_SHARES), "、".join(bad)))
    out = dict(SPLIT_SHARES)
    for k, v in given.items():
        if float(v) < 0:
            raise WorldError("time_model.shares.%s 不能是负数" % k)
        out[str(k)] = float(v)
    if sum(out.values()) > 1.0 + 1e-9:
        raise WorldError("time_model.shares 合计 %.4f 超过 1" % sum(out.values()))
    return out


def _explicit_part(workload: Workload, instance: str, origin: float, t: float) -> Tuple[float, Dict[str, float]]:
    """写了显式解析 / 计划 / 重写耗时的那部分执行:(单次耗时扣掉排队等待的累计 ms, 三项各自的累计 ms)。"""
    sqls = workload.explicit_split(instance)
    busy = sum(workload.cum(s, "ms", origin, t) - sum(workload.cum(s, k, origin, t) for k in QUEUED_SQL_KEYS)
               for s in sqls)
    return busy, {name: sum(workload.cum(s, key, origin, t) for s in sqls) for name, key in EXPLICIT_SPLIT.items()}


def _queued_lock_seconds(actors: Actors, instance: str, origin: float, t: float) -> float:
    """人群与明确会话在 [origin, t) 内等锁的秒数(都包含在 _active_seconds 的活跃秒数里;
    明确会话与等待事件同一口径,等到 granted_at 为止)。"""
    out = 0.0
    for crowd in actors.crowds:
        if crowd.instance == instance and crowd.state == "active" and isinstance(crowd.wait.get("lock"), dict):
            out += crowd.count.integral(origin, t) if t > origin else 0.0
    for exp in actors.explicit:
        if exp.instance != instance:
            continue
        for st in exp.steps:
            if not (st.sql_id or st.text) or st.state or st.shell or not isinstance(st.wait, dict):
                continue
            if not isinstance(st.wait.get("lock"), dict):
                continue
            end = st.granted_at if st.granted_at is not None else st.end
            hi = min(t, end if end is not None else t, st.end if st.end is not None else t)
            lo = max(origin, st.at)
            if hi > lo:
                out += hi - lo
    return out


def time_model(workload: Workload, actors: Actors, instance: str, origin: float, t: float,
               shares: Optional[Mapping[str, float]] = None) -> Dict[str, float]:
    """时间模型各项(微秒)。EXECUTION / PARSE / PLAN 等按固定比例拆(真库里也是 DB_TIME 的组成部分),
    拆分的底数扣掉排队等待 —— SQL 负载里的等同步备落盘与等行锁,加上人群 / 明确会话等锁的时间:锁风暴、同步备变慢时
    DB_TIME 暴涨,解析与计划时间不跟着涨。扣掉的部分全部加回 EXECUTION_TIME,各项之和仍不超过 DB_TIME。
    写了显式解析 / 计划 / 重写耗时的那部分执行也不进底数:三项按显式值记,其余进 EXECUTION_TIME。
    shares:按比例拆的比例(split_shares 的结果),不给用 SPLIT_SHARES。"""
    sqls = top_level(workload.on(instance))
    db_ms = sum(workload.cum(s, "ms", origin, t) for s in sqls)
    cpu_ms = sum(workload.cum(s, "cpu_ms", origin, t) for s in sqls)
    io_ms = sum(workload.cum(s, "io_ms", origin, t) for s in sqls)
    net_ms = sum(workload.cum(s, "net_ms", origin, t) for s in sqls)
    queued_ms = sum(workload.cum(s, k, origin, t) for s in sqls for k in QUEUED_SQL_KEYS)
    extra_active, extra_cpu = _active_seconds(actors, instance, origin, t, workload)
    io_ms += 1000.0 * sum(job_body.time_split(j, workload, origin, t)[2] for j in actors.jobs
                          if j.instance == instance and j.body)
    db_us = db_ms * 1000.0 + extra_active * 1e6
    queued_us = min(queued_ms * 1000.0 + _queued_lock_seconds(actors, instance, origin, t) * 1e6, db_us)
    exp_ms, exp_parts = _explicit_part(workload, instance, origin, t)
    exp_us = min(exp_ms * 1000.0, db_us - queued_us)
    split = {k: (db_us - queued_us - exp_us) * share for k, share in (shares or SPLIT_SHARES).items()}
    for name, ms in exp_parts.items():
        split[name] += ms * 1000.0
    split["EXECUTION_TIME"] += queued_us + max(0.0, exp_us - sum(exp_parts.values()) * 1000.0)
    return {"DB_TIME": db_us, "CPU_TIME": cpu_ms * 1000.0 + extra_cpu * 1e6, **split,
            "NET_SEND_TIME": net_ms * 1000.0, "DATA_IO_TIME": io_ms * 1000.0}


def exec_table_counters(workload: Workload, records: Sequence[Any], table: str) -> Dict[str, float]:
    """明确会话步骤、作业运行这类逐次执行的语句(history.StmtRecord)对某张表计数器的贡献。"""
    out = {k: 0.0 for k in TABLE_KEYS}
    for rec in records:
        sql = workload.by_id(rec.sql_id) if rec.sql_id and not job_body.is_shell(rec) else None
        if sql is None or table not in sql.tables:
            continue
        for k, v in _table_rate_keys(sql, table).items():
            out[k] += v
        heap, idx = _block_split(sql, table)
        out["heap_blks_read"] += rec.blks_read * heap
        out["idx_blks_read"] += rec.blks_read * idx
        out["heap_blks_hit"] += rec.blks_hit * heap
        out["idx_blks_hit"] += rec.blks_hit * idx
    return out
