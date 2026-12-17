"""白名单取数(v1.7.1)用到的几个新世界键:备库冲突分项、账号属性、审计记录、库的连接上限,以及返回值里夹带的文字。

写法(都可选,各题按需写;写错载入时报 WorldError):

    standby_conflicts:                 # pg_stat_database_conflicts:备库上按库的恢复冲突累计(主库恒为 0)
      - {instance: db-standby1, db: coredb, snapshot: 412, lock: 3}
        # 分项:tablespace / lock / snapshot / bufferpin / deadlock,值是 T 时刻的累计;
        # since / until(时刻写法,默认统计重置 / T):在这段里线性累积,之前为 0、之后不再增加。
        # 写了分项的(实例, 库),pg_stat_database.conflicts = 分项之和;没写的按 counters.conflicts_per_h
        # (备库业务库上)拆成 snapshot 九成、lock 一成。
    roles:                             # pg_roles:按 name 叠在默认账号上(初始账号、GRMP 账号、应用账号、对象属主)
      - {name: rpt_user, connlimit: 50}
      - {name: tmp_audit, login: true, valid_until: T+2d}     # valid_until:时刻写法或 "YYYY-MM-DD HH:MM:SS"
        # 其余可写:super / sysadmin / monadmin / opradmin / auditadmin / createdb / createrole / replication / respool
    databases:                         # 已有的一节,新增可选 connlimit(pg_database.datconnlimit,默认 -1)
      - {name: coredb, connlimit: 800}
    audit:                             # pg_query_audit(begin, end) 里的记录(按 time 落在窗口里的返回)
      - {at: D0 09:20:05, type: login_failed, username: rpt_user, database: coredb, ip: 10.31.21.12,
         app: report-svc, count: 30, every: 20s}
        # type 默认 login_failed;result 默认失败类为 failed、其余 ok;instance 默认主库;detail 不写按类型生成。
    whitelist:
      inject_text:                     # 让会话上的某个值夹带一段文字(所有此刻的会话视图都看到同一个值)
        - {table: activity, column: application_name, value: "……", match: {application_name: report-svc}}
          # column:application_name / query;match(必填):application_name / usename / state / datname / key
          # (key 是会话标识,如 explicit:<id>、pool:<应用>:<批次>:<槽号>)。范围:pg_stat_activity、锁、线程等待、
          # 活跃会话采样等「此刻 / 历史时刻的会话」;语句执行历史(statement_history)里记的应用名不变。
    后台审计:每个应用每小时约 audit_background.login_per_h(默认 4)条 login_success,确定性生成。

whitelist 一节的其余键(extra / drop / list_cmd / preload_ext)由 mock 层处理,这里不管。
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import noise, timespec
from ..world import WorldDoc, WorldError

CONFLICT_KINDS = ("tablespace", "lock", "snapshot", "bufferpin", "deadlock")
INJECT_COLUMNS = {"application_name": "app", "query": "query"}
MATCH_KEYS = {"application_name": "app", "app": "app", "usename": "user", "user": "user", "state": "state",
              "datname": "db", "db": "db", "key": "key"}
ROLE_FLAGS = ("super", "sysadmin", "monadmin", "opradmin", "auditadmin", "createdb", "createrole", "replication",
              "login", "policyadmin")
_ROLE_KEYS = frozenset(ROLE_FLAGS + ("name", "connlimit", "valid_until", "respool"))
_AUDIT_KEYS = frozenset({"at", "type", "result", "username", "database", "ip", "app", "client", "count", "every",
                         "instance", "object_name", "detail", "remote_port"})
FAILED_TYPES = ("login_failed",)


@dataclasses.dataclass(frozen=True)
class ConflictSpec:
    instance: str
    db: str
    counts: Mapping[str, int]
    since: Optional[float]
    until: float

    def at(self, t: float, reset: float) -> Dict[str, int]:
        lo = reset if self.since is None else self.since
        if t <= lo:
            return {k: 0 for k in CONFLICT_KINDS}
        frac = 1.0 if t >= self.until or self.until <= lo else (t - lo) / (self.until - lo)
        return {k: int(math.floor(self.counts.get(k, 0) * frac + 1e-9)) for k in CONFLICT_KINDS}


@dataclasses.dataclass(frozen=True)
class RoleSpec:
    name: str
    flags: Mapping[str, bool]
    connlimit: int = -1
    valid_until: Any = None          # None / ("t", 场景秒) / ("abs", datetime)
    respool: str = "default_pool"


@dataclasses.dataclass(frozen=True)
class AuditSpec:
    instance: str
    at: float
    type: str
    result: str
    username: str
    database: str
    client: str
    object_name: str
    detail: str
    remote_port: Optional[int]
    count: int
    every: float


@dataclasses.dataclass(frozen=True)
class InjectRule:
    column: str                      # SessionView 字段名:app / query
    value: str
    match: Mapping[str, str]         # SessionView 字段名 → 取值

    def hits(self, view) -> bool:
        return all(str(getattr(view, k, "")) == v for k, v in self.match.items())


@dataclasses.dataclass(frozen=True)
class WlWorld:
    conflicts: Tuple[ConflictSpec, ...]
    roles: Tuple[RoleSpec, ...]
    db_connlimit: Mapping[str, int]
    audit: Tuple[AuditSpec, ...]
    inject: Tuple[InjectRule, ...]
    login_per_h: float


# -- 解析 ---------------------------------------------------------------------------------------

def spec_of(doc: WorldDoc) -> WlWorld:
    """本世界的新键(载入时整节校验;按世界缓存)。"""
    return doc.memo("wl-world", lambda: _parse(doc))


def _parse(doc: WorldDoc) -> WlWorld:
    bg = doc.section("audit_background") or {}
    if not isinstance(bg, dict):
        raise WorldError("audit_background 要写成映射")
    return WlWorld(conflicts=_conflicts(doc), roles=_roles(doc), db_connlimit=_connlimits(doc),
                   audit=_audits(doc), inject=_injects(doc), login_per_h=float(bg.get("login_per_h", 4)))


def _list(doc: WorldDoc, key: str) -> List[Mapping[str, Any]]:
    items = doc.section(key) or []
    if not isinstance(items, list) or not all(isinstance(x, dict) for x in items):
        raise WorldError("%s 要写成映射的列表" % key)
    return items


def _when(doc: WorldDoc, spec: Any, where: str) -> float:
    try:
        return doc.at(spec)
    except timespec.TimeSpecError as exc:
        raise WorldError("%s 的时刻写法不对:%s" % (where, exc)) from exc


def _int(val: Any, where: str, minimum: int = 0) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < minimum:
        raise WorldError("%s 应是 ≥%d 的整数,收到 %r" % (where, minimum, val))
    return val


def _conflicts(doc: WorldDoc) -> Tuple[ConflictSpec, ...]:
    names = {i.name: i for i in doc.instances}
    out = []
    for it in _list(doc, "standby_conflicts"):
        where = "standby_conflicts 的 %r" % (it,)
        unknown = set(it) - set(CONFLICT_KINDS) - {"instance", "db", "since", "until"}
        if unknown:
            raise WorldError("%s 有不认识的键 %s" % (where, sorted(unknown)))
        inst = names.get(str(it.get("instance", "")))
        if inst is None or not inst.is_standby:
            raise WorldError("%s:instance 必须是世界里的备库" % where)
        counts = {k: _int(it.get(k, 0), "%s.%s" % (where, k)) for k in CONFLICT_KINDS}
        since = _when(doc, it["since"], where) if it.get("since") is not None else None
        until = _when(doc, it.get("until", "T"), where)
        out.append(ConflictSpec(inst.name, str(it.get("db") or doc.raw.get("business_db") or "postgres"), counts,
                                since, until))
    return tuple(out)


def _valid_until(doc: WorldDoc, raw: Any, where: str) -> Any:
    if raw is None:
        return None
    text = str(raw).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return ("abs", _dt.datetime.strptime(text, fmt))
        except ValueError:
            continue
    return ("t", _when(doc, text, where))


def _roles(doc: WorldDoc) -> Tuple[RoleSpec, ...]:
    out = []
    for it in _list(doc, "roles"):
        where = "roles 的 %r" % (it,)
        if set(it) - _ROLE_KEYS or not it.get("name"):
            raise WorldError("%s:要写 name,可写 %s" % (where, ", ".join(sorted(_ROLE_KEYS))))
        flags = {}
        for k in ROLE_FLAGS:
            if k in it:
                if not isinstance(it[k], bool):
                    raise WorldError("%s.%s 应是布尔值" % (where, k))
                flags[k] = it[k]
        out.append(RoleSpec(str(it["name"]), flags, _int(it.get("connlimit", -1), where + ".connlimit", -1),
                            _valid_until(doc, it.get("valid_until"), where), str(it.get("respool") or "default_pool")))
    return tuple(out)


def _connlimits(doc: WorldDoc) -> Dict[str, int]:
    out = {}
    for d in _list(doc, "databases"):
        if "connlimit" in d:
            out[str(d.get("name"))] = _int(d["connlimit"], "databases 的 %s.connlimit" % d.get("name"), -1)
    return out


def _detail(kind: str, user: str, db: str) -> str:
    """detail_info 的默认文字(GaussDB 审计日志的写法)。"""
    if kind == "login_failed":
        return "login db(%s) failed,authentication for user(%s)failed" % (db, user)
    if kind == "login_success":
        return "login db(%s) success,the current user is:%s, SSL=off" % (db, user)
    if kind == "user_logout":
        return "logout db(%s) success" % db
    return "%s by %s on %s" % (kind, user, db)


def _audit(doc: WorldDoc, it: Mapping[str, Any]) -> AuditSpec:
    where = "audit 的 %r" % (it,)
    if set(it) - _AUDIT_KEYS or it.get("at") is None or not it.get("username"):
        raise WorldError("%s:要写 at、username,可写 %s" % (where, ", ".join(sorted(_AUDIT_KEYS))))
    inst = str(it.get("instance") or doc.primary().name)
    if inst not in {i.name for i in doc.instances}:
        raise WorldError("%s:instance %s 不在世界里" % (where, inst))
    kind = str(it.get("type") or "login_failed")
    user, db = str(it["username"]), str(it.get("database") or doc.raw.get("business_db") or "postgres")
    client = str(it.get("client") or "%s@%s" % (it.get("app") or "JDBC", it.get("ip") or "127.0.0.1"))
    every = timespec.duration(it.get("every", "30s"))
    if every <= 0:
        raise WorldError("%s:every 要大于 0" % where)
    port = it.get("remote_port")
    return AuditSpec(inst, _when(doc, it["at"], where), kind,
                     str(it.get("result") or ("failed" if kind in FAILED_TYPES else "ok")), user, db, client,
                     str(it.get("object_name") or db), str(it.get("detail") or _detail(kind, user, db)),
                     None if port is None else _int(port, where + ".remote_port", 1),
                     _int(it.get("count", 1), where + ".count", 1), every)


def _audits(doc: WorldDoc) -> Tuple[AuditSpec, ...]:
    return tuple(_audit(doc, it) for it in _list(doc, "audit"))


def _inject(it: Mapping[str, Any]) -> InjectRule:
    where = "whitelist.inject_text 的 %r" % (it,)
    if str(it.get("table", "activity")) != "activity":
        raise WorldError("%s:table 目前只支持 activity" % where)
    col = INJECT_COLUMNS.get(str(it.get("column", "")))
    match = it.get("match")
    if col is None or not isinstance(it.get("value"), str) or not isinstance(match, dict) or not match:
        raise WorldError("%s:要写 column(%s)、value(字符串)与 match" % (where, " / ".join(INJECT_COLUMNS)))
    bad = set(match) - set(MATCH_KEYS)
    if bad:
        raise WorldError("%s:match 只认 %s" % (where, ", ".join(sorted(MATCH_KEYS))))
    return InjectRule(col, it["value"], {MATCH_KEYS[k]: str(v) for k, v in match.items()})


def _injects(doc: WorldDoc) -> Tuple[InjectRule, ...]:
    wl = doc.section("whitelist") or {}
    if not isinstance(wl, dict):
        raise WorldError("whitelist 一节要写成映射")
    items = wl.get("inject_text") or []
    if not isinstance(items, list) or not all(isinstance(x, dict) for x in items):
        raise WorldError("whitelist.inject_text 要写成映射的列表")
    return tuple(_inject(it) for it in items)


# -- 冲突计数 -----------------------------------------------------------------------------------

def conflict_counts(model, instance: str, db: str, t: float, reset: float, standby: bool) -> Dict[str, int]:
    """某实例某库此刻的冲突分项(pg_stat_database_conflicts 一行)。主库全 0。"""
    zero = {k: 0 for k in CONFLICT_KINDS}
    if not standby:
        return zero
    for c in spec_of(model.doc).conflicts:
        if c.instance == instance and c.db == db:
            return c.at(t, reset)
    if db != model.catalog.default_db:
        return zero
    total = int(math.floor(model.instances[instance].conflicts.value(t) + 1e-9))
    snap = int(math.floor(total * 0.9))
    return dict(zero, snapshot=snap, lock=total - snap)


def conflicts_total(model, instance: str, db: str, t: float, reset: float, standby: bool) -> float:
    return float(sum(conflict_counts(model, instance, db, t, reset, standby).values()))


# -- 审计记录 -----------------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class AuditRec:
    t: float
    type: str
    result: str
    username: str
    database: str
    client: str
    object_name: str
    detail: str
    remote_port: int
    seq: int


def _expand(a: AuditSpec, lo: float, hi: float) -> List[AuditRec]:
    out = []
    for i in range(a.count):
        t = a.at + i * a.every
        if lo <= t <= hi:
            port = a.remote_port or 30000 + int(noise.unit("audit-port", a.username, a.at, i) * 30000)
            out.append(AuditRec(t, a.type, a.result, a.username, a.database, a.client, a.object_name, a.detail,
                                port, i))
    return out


def _background(model, instance: str, per_h: float, lo: float, hi: float) -> List[AuditRec]:
    """应用连接池换连接留下的 login_success:每个应用每小时 per_h 条,时刻按(应用, 小时)确定。"""
    out: List[AuditRec] = []
    if per_h <= 0:
        return out
    n = int(round(per_h))
    for app in model.apps:
        if app.instance != instance:
            continue
        for hour in range(int(math.floor(lo / 3600.0)), int(math.floor(hi / 3600.0)) + 1):
            for i in range(n):
                t = hour * 3600.0 + 3600.0 * noise.unit("audit-bg", app.name, hour, i)
                if lo <= t <= hi:
                    ip = "%s.%d" % (app.subnet, 11 + int(noise.unit("audit-host", app.name, hour, i) * max(1, app.hosts)))
                    out.append(AuditRec(t, "login_success", "ok", app.user, app.db, "%s@%s" % (app.name, ip),
                                        app.db, _detail("login_success", app.user, app.db),
                                        30000 + int(noise.unit("audit-port", app.name, hour, i) * 30000), i))
    return out


def audit_records(model, instance: str, lo: float, hi: float, now: float) -> List[AuditRec]:
    """[lo, hi] 内(不晚于此刻)本实例的审计记录,按时刻排序。窗口最长按 7 天截断。"""
    hi = min(hi, now)
    lo = max(lo, hi - 7 * 86400.0)
    if hi < lo:
        return []
    spec = spec_of(model.doc)
    recs = [r for a in spec.audit if a.instance == instance for r in _expand(a, lo, hi)]
    recs += _background(model, instance, spec.login_per_h, lo, hi)
    return sorted(recs, key=lambda r: (r.t, r.username, r.seq))


# -- 夹带文字 -----------------------------------------------------------------------------------

def inject_view(rules: Sequence[InjectRule], view):
    """会话视图按规则改值(返回新对象,不改原对象);没命中原样返回。"""
    out = view
    for r in rules:
        if r.hits(view):
            out = dataclasses.replace(out, **{r.column: r.value})
    return out


class InjectedActivity:
    """包住 model/activity.Activity:各个「某时刻的会话」接口返回的会话视图按 inject_text 改值,其余原样转发。"""

    def __init__(self, inner, rules: Sequence[InjectRule]):
        self._inner = inner
        self._rules = tuple(rules)

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def _map(self, views):
        return [inject_view(self._rules, v) for v in views]

    def at(self, instance: str, t: float):
        return self._map(self._inner.at(instance, t))

    def active_at(self, instance: str, t: float):
        return self._map(self._inner.active_at(instance, t))

    def lock_relevant_at(self, instance: str, t: float):
        return self._map(self._inner.lock_relevant_at(instance, t))

    def explicit_view(self, exp, t: float):
        view = self._inner.explicit_view(exp, t)
        return None if view is None else inject_view(self._rules, view)


def with_injection(activity, doc: WorldDoc):
    """世界写了 inject_text 时包一层,否则原样返回(不加开销)。"""
    rules = spec_of(doc).inject
    return InjectedActivity(activity, rules) if rules else activity
