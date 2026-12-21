"""存储过程 / 函数:世界文件的 procedures 一节(proc 家族自己解析,核心不认这一节)。

写法(实体列表,按 name 合并;统一环境的默认值在场景目录 _base/proc.yaml):
  procedures:
    - name: batch.p_eod_settle            # schema.名;包内过程写 schema.包.名
      kind: procedure                     # procedure(默认)/ function
      args: "p_date date"                 # 源码里的形参写法(pg_get_function_arguments 按类型规范化后输出)
      returns: varchar                    # 函数的返回类型(只用于 ADM_SOURCE 的头一行)
      owner: app_owner                    # 属主(ADM_SOURCE 的 owner),默认 app_owner
      oid: 41237                          # 可选;不写按名字确定性分配
      db: coredb                          # 可选,默认业务库
      instance: db-primary                # 可选,默认主库:调用统计记在哪个实例
      created: T-400d                     # 可选:建过程的时刻(之前查不到)
      modified: T-35d                     # 可选:最后一次 CREATE OR REPLACE
      volatility: stable                  # 可选:immutable / stable / volatile(pg_proc.provolatile);不写按 VOLATILE
      body: |                             # AS 之后的源码(声明区 + BEGIN … END;),照生产写法;不要写 unique_sql_id
        v_cnt integer := 0;
      BEGIN
        ...
      END;
      # —— 调用统计(pg_stat_user_functions,自统计重置起;下面几种来源相加)——
      call_sql: 3518842067                # 顶层 CALL 在 sqls 里的 id:负载积分 + 执行完的作业 / 明确会话步骤,
                                          #   与 Top SQL 里这条 CALL 的次数、耗时同一口径
      runs:                               # 不经 SQL 负载、作业的离散执行(结束时计数器 +1、总耗时 + 本次时长)
        - {start: D-1 01:00:00, s: 730}               # 单次:s / ms 给时长,或 end 给结束时刻;self_s / self_ms 给自身耗时
        - {first: D-36 01:00:00, every: 1d, until: D-2 02:00:00, s: {min: 712, max: 734}}   # 周期:s 写区间或列表
        - {clock: "01:00:00", every: 1d, s: 730}      # 或只写每天的钟点(从实例启动前一天排起,没有题面钟点按正午换算)
      invoked_by:                         # 函数在 SQL 里被调用:随该 SQL 的执行次数累计
        - {sql: 3077621904, per_exec: 1, ms: 0.005, ms_from: 3304718826}   # 总耗时 = 次数 × ms + ms_from 那条 SQL 的累计耗时
      called_by: {proc: batch.p_eod_settle, per_call: 1187, share: 0.6569} # 嵌套:父过程每执行一次调 per_call 次,
                                          #   share = 父过程总耗时里花在本过程的比例(父过程 runs 写了 self 时可不写)
      statements:                         # 过程体内的 SQL:步骤编号、unique_sql_id(与 sqls 对应),可选声明此刻的估算计划
        - {step: S17, sql: 2207341856, plan: "HashAggregate  (cost=…)\n  ->  …"}
        - {step: S1, sql: 2846130597, plan: [{from: start, text: "…"}, {from: D0 09:03:10, text: "…"}]}
库内定时作业(scheduled_jobs,model/env_jobs.py)的 what 调到某个过程的,每次成功跑完也记一次调用(与 pg_job 一致)。
父过程的自身耗时 = 总耗时 - 各子过程的耗时(runs 写了 self_s / self_ms 的以它为准)。
嵌套子过程在父过程运行期间按进度累计(PRC-3 的 f_next_serial 在过程跑着时计数就在涨),父过程自己在结束时才 +1。
"""
from __future__ import annotations

import math
import weakref
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import identity as ident_mod
from .. import noise, timespec
from ..world import WorldDoc, WorldError

SECTION = "procedures"
DEFAULT_OWNER = "app_owner"
_KINDS = ("procedure", "function")
_NOON = 12 * 3600.0          # 没有题面钟点时把提问时刻当正午(与 model/env_jobs.py 一致)


@dataclass(frozen=True)
class Run:
    """一次离散执行(场景秒)。self_ms 为 None 时由子过程推。"""
    start: float
    end: float
    self_ms: Optional[float] = None

    @property
    def ms(self) -> float:
        return (self.end - self.start) * 1000.0


@dataclass(frozen=True)
class Invoke:
    sql_id: int
    per_exec: float
    ms: float
    ms_from: int = 0
    factor: float = 1.0


@dataclass(frozen=True)
class CalledBy:
    proc: str
    per_call: float
    share: Optional[float]


@dataclass(frozen=True)
class PlanVersion:
    since: float
    text: str


@dataclass(frozen=True)
class Statement:
    step: str
    sql_id: int
    plans: Tuple[PlanVersion, ...] = ()
    match: Tuple[str, ...] = ()

    def plan_at(self, t: float) -> Optional[str]:
        hit = [p for p in self.plans if p.since <= t]
        return hit[-1].text if hit else None


@dataclass(frozen=True)
class Proc:
    schema: str
    package: str
    name: str
    kind: str
    args: str
    returns: str
    owner: str
    oid: int
    db: str
    instance: str
    created: float
    modified: Optional[float]
    body: str
    lang: str
    call_sql: int
    runs: Tuple[Run, ...]
    invoked_by: Tuple[Invoke, ...]
    called_by: Optional[CalledBy]
    statements: Tuple[Statement, ...] = ()
    extra: Mapping[str, Any] = field(default_factory=dict)

    @property
    def qualified(self) -> str:
        return ".".join(x for x in (self.schema, self.package, self.name) if x)

    def exists(self, t: float) -> bool:
        return self.created <= t


@dataclass(frozen=True)
class Procedures:
    procs: Tuple[Proc, ...]

    def by_name(self, qualified: str) -> Optional[Proc]:
        q = qualified.lower()
        return next((p for p in self.procs if p.qualified.lower() == q), None)

    def children_of(self, parent: Proc) -> Tuple[Proc, ...]:
        q = parent.qualified.lower()
        return tuple(p for p in self.procs if p.called_by and p.called_by.proc.lower() == q)

    def in_db(self, db: str, t: float) -> Tuple[Proc, ...]:
        return tuple(p for p in self.procs if p.db == db and p.exists(t))

    def packages(self, db: str, t: float) -> Tuple[Tuple[str, str], ...]:
        """(schema, 包名),去重保序。"""
        seen: Dict[Tuple[str, str], None] = {}
        for p in self.in_db(db, t):
            if p.package:
                seen.setdefault((p.schema, p.package), None)
        return tuple(seen)


# ---------------------------------------------------------------- 解析

def _split_name(raw: Any) -> Tuple[str, str, str]:
    parts = str(raw or "").strip().lower().split(".")
    if len(parts) == 2 and all(parts):
        return parts[0], "", parts[1]
    if len(parts) == 3 and all(parts):
        return parts[0], parts[1], parts[2]
    raise WorldError("procedures 的 name 要写成 schema.名 或 schema.包.名:%r" % (raw,))


def _seconds(spec: Mapping[str, Any], stem: str) -> Optional[float]:
    """s / ms(或 self_s / self_ms)→ 秒。"""
    if stem + "s" in spec:
        return float(spec[stem + "s"])
    if stem + "ms" in spec:
        return float(spec[stem + "ms"]) / 1000.0
    return None


def _single_run(spec: Mapping[str, Any], doc: WorldDoc, where: str) -> Run:
    start = doc.at(spec["start"])
    dur = _seconds(spec, "")
    end = doc.at(spec["end"]) if "end" in spec else (start + dur if dur is not None else None)
    if end is None or end < start:
        raise WorldError("%s 的 runs 单次要写 end 或 s / ms,且结束不早于开始:%r" % (where, dict(spec)))
    self_s = _seconds(spec, "self_")
    return Run(start, end, None if self_s is None else self_s * 1000.0)


def _first_run(spec: Mapping[str, Any], doc: WorldDoc, every: float, where: str) -> float:
    """周期的第一次:写了 first 用它;只写 clock 的取提问当天那个钟点,再往前推到实例启动前一天(与 pg_job 同一换算)。"""
    if "first" in spec:
        return doc.at(spec["first"])
    if "clock" not in spec:
        raise WorldError("%s 的 runs 周期要写 first 或 clock" % where)
    clock = str(spec["clock"])
    anchor = doc.at("D0 %s" % clock) if doc.question_clock else timespec.clock_seconds(clock) - _NOON
    floor = doc.at(spec["since"]) if "since" in spec else doc.instance_start - 86400.0
    return anchor - math.floor((anchor - floor) / every) * every


def _periodic_runs(spec: Mapping[str, Any], doc: WorldDoc, where: str) -> List[Run]:
    every = timespec.duration(spec["every"])
    if every <= 0:
        raise WorldError("%s 的 runs 周期 every 要大于 0" % where)
    first = _first_run(spec, doc, every, where)
    until = doc.at(spec.get("until", "T+30d"))
    durs = spec.get("s", spec.get("ms"))
    scale = 0.001 if "s" not in spec and "ms" in spec else 1.0
    out, i = [], 0
    while first + i * every <= until and i < 5000:
        start = first + i * every
        out.append(Run(start, start + _nth_duration(durs, i, where) * scale))
        i += 1
    return out


def _nth_duration(durs: Any, i: int, where: str) -> float:
    if isinstance(durs, list) and durs:
        return float(durs[i % len(durs)])
    if isinstance(durs, dict) and "min" in durs and "max" in durs:
        lo, hi = float(durs["min"]), float(durs["max"])
        return lo + noise.unit("procrun", where, i) * (hi - lo)
    if isinstance(durs, (int, float)) and not isinstance(durs, bool):
        return float(durs)
    raise WorldError("%s 的 runs 周期要写 s(或 ms):数字、列表或 {min, max}" % where)


def _runs(raw: Any, doc: WorldDoc, where: str) -> Tuple[Run, ...]:
    out: List[Run] = []
    for spec in raw or []:
        if not isinstance(spec, dict):
            raise WorldError("%s 的 runs 元素要写成映射:%r" % (where, spec))
        out.extend(_periodic_runs(spec, doc, where) if "every" in spec else [_single_run(spec, doc, where)])
    return tuple(sorted(out, key=lambda r: r.start))


def _invokes(raw: Any, where: str) -> Tuple[Invoke, ...]:
    out = []
    for spec in raw or []:
        if not isinstance(spec, dict) or "sql" not in spec:
            raise WorldError("%s 的 invoked_by 元素要写 sql:%r" % (where, spec))
        out.append(Invoke(sql_id=int(spec["sql"]), per_exec=float(spec.get("per_exec", 1.0)),
                          ms=float(spec.get("ms", 0.0)), ms_from=int(spec.get("ms_from", 0) or 0),
                          factor=float(spec.get("factor", 1.0))))
    return tuple(out)


def _called_by(raw: Any, where: str) -> Optional[CalledBy]:
    if not raw:
        return None
    if not isinstance(raw, dict) or "proc" not in raw:
        raise WorldError("%s 的 called_by 要写 proc:%r" % (where, raw))
    share = raw.get("share")
    return CalledBy(proc=str(raw["proc"]).lower(), per_call=float(raw.get("per_call", 1.0)),
                    share=None if share is None else float(share))


def _plans(raw: Any, doc: WorldDoc) -> Tuple[PlanVersion, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        return (PlanVersion(float("-inf"), raw.strip("\n")),)
    out = []
    for item in raw:
        frm = item.get("from", "start")
        since = float("-inf") if frm == "start" else doc.at(frm)
        out.append(PlanVersion(since, str(item.get("text", "")).strip("\n")))
    return tuple(sorted(out, key=lambda p: p.since))


def _statements(raw: Any, doc: WorldDoc, where: str) -> Tuple[Statement, ...]:
    out = []
    for spec in raw or []:
        if not isinstance(spec, dict):
            raise WorldError("%s 的 statements 元素要写成映射:%r" % (where, spec))
        out.append(Statement(step=str(spec.get("step", "")), sql_id=int(spec.get("sql", 0) or 0),
                             plans=_plans(spec.get("plan"), doc),
                             match=tuple(str(x).lower() for x in spec.get("match") or ())))
    return tuple(out)


_KEYS = frozenset({"name", "kind", "args", "returns", "owner", "oid", "db", "instance", "created", "modified", "body",
                   "lang", "call_sql", "runs", "invoked_by", "called_by", "statements"})


def _proc(spec: Mapping[str, Any], doc: WorldDoc, default_db: str, primary: str) -> Proc:
    schema, package, name = _split_name(spec.get("name"))
    where = "过程 %s" % spec.get("name")
    kind = str(spec.get("kind", "procedure")).lower()
    if kind not in _KINDS:
        raise WorldError("%s 的 kind 只能是 procedure / function:%r" % (where, kind))
    body = str(spec.get("body") or "")
    if not body.strip():
        raise WorldError("%s 没写 body(AS 之后的源码)" % where)
    default_created = doc.instance_start - 86400 * (300 + int(noise.unit("proc-created", name) * 400))
    return Proc(schema=schema, package=package, name=name, kind=kind, args=str(spec.get("args", "")).strip(),
                returns=str(spec.get("returns", "")).strip(), owner=str(spec.get("owner", DEFAULT_OWNER)),
                oid=int(spec["oid"]) if spec.get("oid") else ident_mod.oid_for("proc", schema, package, name),
                db=str(spec.get("db", default_db)), instance=str(spec.get("instance", primary)),
                created=doc.at(spec["created"]) if spec.get("created") else default_created,
                modified=doc.at_or_none(spec.get("modified")), body=body, lang=str(spec.get("lang", "plpgsql")),
                call_sql=int(spec.get("call_sql", 0) or 0), runs=_runs(spec.get("runs"), doc, where),
                invoked_by=_invokes(spec.get("invoked_by"), where), called_by=_called_by(spec.get("called_by"), where),
                statements=_statements(spec.get("statements"), doc, where),
                extra={k: v for k, v in spec.items() if k not in _KEYS})


def build(doc: WorldDoc, default_db: str) -> Procedures:
    primary = doc.primary().name
    procs = tuple(_proc(s, doc, default_db, primary) for s in doc.section(SECTION) or [])
    names = [p.qualified for p in procs]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise WorldError("procedures 重名:%s" % ", ".join(dup))
    known = {n.lower() for n in names}
    for p in procs:
        if p.called_by and p.called_by.proc not in known:
            raise WorldError("过程 %s 的 called_by 指向世界里没有的过程 %s" % (p.qualified, p.called_by.proc))
    return Procedures(procs)


_CACHE: "weakref.WeakKeyDictionary[Any, Procedures]" = weakref.WeakKeyDictionary()


def of(model) -> Procedures:
    """WorldModel → 编译好的 procedures(每个世界只解析一次)。"""
    hit = _CACHE.get(model)
    if hit is None:
        hit = build(model.doc, model.catalog.default_db)
        _CACHE[model] = hit
    return hit


def schemas_of(procs: Sequence[Proc]) -> Tuple[str, ...]:
    return tuple(dict.fromkeys(p.schema for p in procs))
