"""定时作业的过程体(jobs[].body):一次运行 = 顶层 CALL + 过程体内依次执行、首尾相接的语句。

写法(jobs 里的一项):
  sql: 3518842067                                          # 顶层 CALL
  body:                                                    # 依次执行、首尾相接;一次运行的时长 = 各步之和,
    - {sql: 2207341790, dur: 61.8}                         #   所以写了 body 就不再写 durations
    - {sql: 2207341856, durations: [233.5, 228.9, 1797.4]} # 按运行序号循环(与作业的 durations 同一规则)
    - {sql: 1206834146, dur: 18.5, wait: {mix: {cpu: 0.4, DataFileRead: 0.6}}}   # 可选,见下

口径(instr_unique_sql_track_type = all 时过程内语句也单独记录;用 body 的世界要把这个参数配成 all):
  - 语句级(dbe_perf.statement / summary_statement / statement_history、WDR Top SQL):顶层 CALL 与内层语句都有。
    CALL 那条记录显式标成过程外壳(extra["shell"] = True),它的 CPU / 读盘 / 锁 / 读块是本次各内层之和;
    内层记录带 extra["parent_sql_id"] = CALL 的 sql_id(对应真库的 parent_unique_sql_id)。
  - 库级(pg_stat_database、表计数器、实例时间模型):跳过外壳只算内层 —— CALL 的时长就是内层之和,同一段时间不重复计。
  - 内层一次执行的 CPU / 读盘 / 锁 / 读块 = 该 SQL 开始时所在负载段的单次值 × 实际时长 / 单次耗时;
    返回行数、内存取单次值。该 SQL 没有单次耗时的,按这一步的等待写法拆(同明确会话的步骤)。
  - 这一步的 wait 只管「会话此刻在等什么」与等待事件累计;不写时按单次耗时里读盘与其余的比例混合。
  - 运行中:会话的 query 是 CALL 的正文,sql_id 是此刻正在执行的那条内层语句,等待按这一步的分项比例抽。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from ..world import WorldError

SHELL_KEY = "shell"
PARENT_KEY = "parent_sql_id"
_SCALED = ("cpu_ms", "io_ms", "lock_ms", "lwlock_ms", "blks_read", "blks_hit")
_SUMMED = _SCALED                      # 外壳记录取各内层之和的分项


@dataclass(frozen=True)
class BodyStep:
    sql_id: int
    durations: Tuple[float, ...]       # 秒,按运行序号循环;只写 dur 时只有一个元素
    wait: Mapping[str, Any]

    def length(self, i: int) -> float:
        return self.durations[i % len(self.durations)]


Span = Tuple[BodyStep, float, float]


# -- 解析 ----------------------------------------------------------------------

def parse(spec: Mapping[str, Any], where: str) -> Tuple[BodyStep, ...]:
    """jobs[] 一项里的 body;没写给空元组(作业行为与以前完全一样)。"""
    raw = spec.get("body")
    if raw is None:
        return ()
    if not isinstance(raw, list) or not raw:
        raise WorldError("%s 的 body 要写成非空列表(每项 {sql: ..., dur: 秒} 或 {sql: ..., durations: [...]})" % where)
    if spec.get("durations"):
        raise WorldError("%s 写了 body 就不要再写 durations:一次运行的时长就是 body 各步之和" % where)
    return tuple(_step(item, "%s 的 body 第 %d 步" % (where, n)) for n, item in enumerate(raw, 1))


def _step(item: Any, where: str) -> BodyStep:
    if not isinstance(item, Mapping) or "sql" not in item:
        raise WorldError("%s 要写成 {sql: SQL 编号, dur: 秒}" % where)
    durs = item.get("durations")
    if durs is None and "dur" not in item:
        raise WorldError("%s 缺时长:写 dur(每次一样)或 durations(按运行序号循环)" % where)
    wait = item.get("wait") or {}
    if not isinstance(wait, Mapping):
        raise WorldError("%s 的 wait 要写成映射,如 {mix: {cpu: 0.4, DataFileRead: 0.6}}" % where)
    try:
        sql_id = int(item["sql"])
        vals = tuple(float(v) for v in (durs if isinstance(durs, list) else [item["dur"]]))
    except (TypeError, ValueError) as exc:
        raise WorldError("%s 的 sql / 时长认不出:%s" % (where, exc)) from exc
    if not vals or min(vals) <= 0:
        raise WorldError("%s 的时长要是正数" % where)
    return BodyStep(sql_id=sql_id, durations=vals, wait=dict(wait))


# -- 时间轴 --------------------------------------------------------------------

def total(body: Sequence[BodyStep], i: int) -> float:
    """第 i 次运行的总时长(秒)= 各步之和(从 0 起依次累加,与 spans 的末端逐位相同)。"""
    acc = 0.0
    for step in body:
        acc += step.length(i)
    return acc


def spans(body: Sequence[BodyStep], i: int, start: float) -> List[Span]:
    """第 i 次运行(从 start 起)各步的 (步, 开始, 结束):首尾相接,末端 = start + total(body, i)。"""
    out: List[Span] = []
    acc = 0.0
    for step in body:
        lo = start + acc
        acc += step.length(i)
        out.append((step, lo, start + acc))
    return out


def step_at(body: Sequence[BodyStep], i: int, start: float, t: float) -> Optional[Span]:
    """第 i 次运行里 t 时刻正在执行的那一步。"""
    return next((sp for sp in spans(body, i, start) if sp[1] <= t < sp[2]), None)


# -- 分项比例 ------------------------------------------------------------------

def _ratio(sql, t: float, key: str) -> Optional[float]:
    """该 SQL 在 t 所在负载段的「单次分项 / 单次耗时」;没有单次耗时给 None。"""
    if sql is None:
        return None
    ms = sql.per_call(t, "ms")
    return sql.per_call(t, key) / ms if ms > 0 else None


def step_mix(step: BodyStep, sql, t: float) -> Dict[str, float]:
    """这一步的等待混合:写了 wait 用写的;否则按单次耗时里读盘与其余的比例(读盘事件取该 SQL 的事件映射)。"""
    if step.wait.get("mix"):
        return {str(k): float(v) for k, v in dict(step.wait["mix"]).items()}
    if step.wait.get("event"):
        return {str(step.wait["event"]): 1.0}
    io = _ratio(sql, t, "io_ms")
    if not io:
        return {"cpu": 1.0}
    event = str(getattr(sql, "events", {}).get("io", "DataFileRead"))
    return {"cpu": max(0.0, 1.0 - io), event: min(1.0, io)}


def _cpu_share(step: BodyStep, sql, t: float) -> float:
    cpu = _ratio(sql, t, "cpu_ms")
    if cpu is not None:
        return min(1.0, cpu)
    mix = step_mix(step, sql, t)
    return float(mix.get("cpu", 0.0)) / (sum(mix.values()) or 1.0)


def _io_share(step: BodyStep, sql, t: float) -> float:
    io = _ratio(sql, t, "io_ms")
    if io is not None:
        return min(1.0, io)
    mix = step_mix(step, sql, t)
    return sum(v for k, v in mix.items() if k not in ("cpu", "CPU", "none")) / (sum(mix.values()) or 1.0)


def _overlaps(job, origin: float, t: float) -> Iterator[Tuple[BodyStep, float, float, float]]:
    """[origin, t) 内各次运行各步的 (步, 步开始, 交集秒数, 整步秒数);进行中的按已过的部分计。"""
    for i, s, _e in job.runs_between(origin, t):
        for step, lo, hi in spans(job.body, i, s):
            secs = min(t, hi) - max(origin, lo)
            if secs > 0:
                yield step, lo, secs, hi - lo


def time_split(job, workload, origin: float, t: float) -> Tuple[float, float, float]:
    """带 body 的作业在 [origin, t) 内的 (活跃秒, 其中 CPU 秒, 其中读盘秒),按各步的比例累加,每段时间只算一次。"""
    active = cpu = io = 0.0
    for step, lo, secs, _whole in _overlaps(job, origin, t):
        sql = workload.by_id(step.sql_id)
        active += secs
        cpu += secs * _cpu_share(step, sql, lo)
        io += secs * _io_share(step, sql, lo)
    return active, cpu, io


def mix_segments(job, workload, origin: float, t: float) -> Iterator[Tuple[Dict[str, float], float, float]]:
    """等待事件累计用:各步的 (等待混合, 交集秒数, 整步秒数)。"""
    for step, lo, secs, whole in _overlaps(job, origin, t):
        yield step_mix(step, workload.by_id(step.sql_id), lo), secs, whole


# -- 执行记录 ------------------------------------------------------------------

def is_shell(rec: Any) -> bool:
    """这条执行记录是不是带 body 的作业的顶层 CALL(过程外壳):库级汇总跳过它,只算内层。"""
    return bool(getattr(rec, "extra", None) and rec.extra.get(SHELL_KEY))


def run_records(job, i: int, s: float, e: float, workload, a: float, b: float, threshold_ms: float,
                sql_text: Callable[[int], str], make: Callable[..., Any]) -> List[Any]:
    """第 i 次运行在 [a, b) 内结束、达到阈值的记录:内层各步 + 顶层 CALL(外壳)。make 是 history._record。"""
    pid = job.pid_of(i)                                   # per_run 的作业每次运行是新会话
    inner = [_inner(job, pid, step, lo, hi, workload, sql_text, make) for step, lo, hi in spans(job.body, i, s)]
    out = [r for r in inner if a <= r.finish < b and r.duration_ms >= threshold_ms]
    if a <= e < b and (e - s) * 1000.0 >= threshold_ms:
        out.append(_shell(job, pid, s, e, inner, workload, sql_text, make))
    return out


def _inner(job, pid: int, step: BodyStep, lo: float, hi: float, workload, sql_text, make):
    sql = workload.by_id(step.sql_id)
    rec = make(workload, step.sql_id, sql_text(step.sql_id), job.app, job.user, job.db, pid, job.client,
               lo, hi, "job", step.wait or {"mix": step_mix(step, sql, lo)})
    extra = {PARENT_KEY: job.sql_id}
    ms = sql.per_call(lo, "ms") if sql is not None else 0.0
    if ms <= 0:
        return replace(rec, extra=extra)
    factor = (hi - lo) * 1000.0 / ms
    return replace(rec, extra=extra, **{k: sql.per_call(lo, k) * factor for k in _SCALED})


def _shell(job, pid: int, s: float, e: float, inner: Sequence[Any], workload, sql_text, make):
    rec = make(workload, job.sql_id, sql_text(job.sql_id), job.app, job.user, job.db, pid, job.client,
               s, e, "job", job.wait)
    sums = {k: sum(float(getattr(r, k)) for r in inner) for k in _SUMMED}
    return replace(rec, extra={SHELL_KEY: True}, **sums)
