"""连接上限用满作因果闭环(v1.7.2 rc9):同一对象、同一口径的上限读数与此刻的合计用量,用量不小于上限。

口径必须严格对齐,不同口径不配对:
  · 库:库级上限(datconnlimit)↔ 这个库此刻的连接合计;
  · 账号:账号级上限(rolconnlimit)↔ 这个账号此刻的连接合计;
  · 实例:max_connections ↔ 实例此刻的客户端连接合计(首诊连接构成那一条)。
合计只认白名单里只按该对象分组的一行(对象里只有这一列):按应用、按账号这类更细维度拆开的行只是一部分,不能当合计;
按时段汇总的行(摘要以「时段」开头)是一段时间里的量,不是此刻;累计计数列(自统计重置以来)不是此刻的连接数。
上限只认大于 0 的整数(-1 表示不限)。时间吻合由证据门另核(grounding._saturated_link)。

另给退回提示用的「还差同一对象的合计」(total_steps):有上限读数、没有同一对象的合计时,从台账里找同一对象按更细维度
拆开的那次白名单取数,写明用哪个条目、按哪列过滤分组、对哪列求和。条目号、列名、对象名都取自运行时的台账。
只读台账条目,不改台账,纯函数。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, List, Optional, Sequence, Tuple

from .. import cumulative
from ..triage.conn_mix import MIX_METRIC, MIX_SOURCE
from . import readings


@dataclass(frozen=True)
class Scope:
    """一类连接上限:标识对象的列名与上限列名。"""
    name: str
    keys: Tuple[str, ...]
    limits: Tuple[str, ...]


DATABASE = Scope("库", ("datname", "dbname", "db_name", "database_name"), ("datconnlimit",))
ROLE = Scope("账号", ("rolname", "usename", "username", "user_name", "role_name"), ("rolconnlimit",))
SCOPES = (DATABASE, ROLE)
INSTANCE = "实例"
INSTANCE_LIMIT = "max_connections"
# 因果闭环没过时缺口说明的后半句(接在 grounding.CHAIN_MISSING 后面)。也进潜在根因的「还差什么」,只写缺哪类读数;
# 用哪个条目、怎么求合计只写在退回提示里(proof_combo)
LIMIT_MISSING = ("（或与上限读数同一对象、同一口径的此刻合计用量：合计不小于上限就把对象和现象连起来了；"
                 "按更细维度拆开的几行只是一部分，不能相加当合计）")
_SETTING_METRICS = ("现值", "setting")           # gaussdb-config 记的参数现值、白名单 pg_settings 一行的 setting 列
# 此刻连接数的列名(合计用量);不认裸 count / cnt:什么都能数
_USAGE = re.compile(r"^(?:numbackends|backends?|conns?|connections?|"
                    r"(?:conn|conns|connection|connections|backend|session)_(?:cnt|count|num|total))$", re.I)
_ENTRY_NO = re.compile(r"#(\S+)")
_LOCAL_SQL = re.compile(r"本地再加工 (.*?)(?:；结果 |$)")
_AGGREGATE = re.compile(r"\b(sum|count)\s*\(\s*(\*|[a-z_][\w$]*)\s*\)\s*(?:as\s+)?\"?([a-z_][\w$]*)", re.I)


@dataclass(frozen=True)
class Reading:
    """一条上限或用量读数落在哪个口径、哪个对象上。"""
    scope: str
    target: str
    value: int
    item: Any


@dataclass(frozen=True)
class TotalStep:
    """还差同一对象的合计时的下一步。entry 为空表示台账里没有可照做的条目(退回提示改用通用说法)。"""
    limit: Any
    scope: str
    target: str
    entry: str = ""
    key: str = ""
    column: str = ""          # 求和的列;"*" 表示数行数
    alias: str = ""
    overview: Any = None
    rows: Tuple[Any, ...] = ()


def _int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value if value is not None else "").strip()
    return int(text) if re.fullmatch(r"-?\d+", text) else None


def object_pairs(item: Any) -> List[Tuple[str, str]]:
    """白名单对象「列=值，列=值」拆成 (列, 值);截短过的值(以 … 结尾)不认,整串不是这种写法时为空。"""
    objects = getattr(item, "objects", ()) or ()
    pairs = []
    for part in str(objects[0] if objects else "").split("，"):
        name, sep, value = part.partition("=")
        if not (sep and name.strip() and value.strip()) or value.endswith("…"):
            return []
        pairs.append((name.strip().lower(), value.strip()))
    return pairs


def _keyed(item: Any, scope: Scope) -> List[Tuple[str, str]]:
    return [(name, value) for name, value in object_pairs(item) if name in scope.keys]


def limit_reading(item: Any) -> Optional[Reading]:
    """大于 0 的连接上限读数:库级 / 账号级上限列(对象里带着库名 / 账号名),或实例的 max_connections。"""
    value = _int(getattr(item, "value", None))
    if value is None or value <= 0:
        return None
    metric = str(getattr(item, "metric", "") or "").lower()
    for scope in SCOPES:
        keyed = _keyed(item, scope)
        if metric in scope.limits and len(keyed) == 1:
            return Reading(scope.name, keyed[0][1], value, item)
    objects = [str(o).strip().lower() for o in getattr(item, "objects", ()) or ()]
    named = objects[:1] in ([INSTANCE_LIMIT], ["name=" + INSTANCE_LIMIT])
    if metric == INSTANCE_LIMIT or (named and metric in _SETTING_METRICS):
        return Reading(INSTANCE, INSTANCE, value, item)
    return None


def usage_reading(item: Any) -> Optional[Reading]:
    """此刻的合计用量:白名单里只按库 / 账号分组的一行连接数,或首诊记的实例客户端连接合计。"""
    value = _int(getattr(item, "value", None))
    if value is None or value < 0:
        return None
    if getattr(item, "source", "") == MIX_SOURCE and getattr(item, "metric", "") == MIX_METRIC:
        return Reading(INSTANCE, INSTANCE, value, item)
    metric = str(getattr(item, "metric", "") or "")
    if not (readings.is_wl(item) and _USAGE.match(metric)) or cumulative.is_counter(metric) or _windowed(item):
        return None
    pairs = object_pairs(item)
    for scope in SCOPES:
        if len(pairs) == 1 and pairs[0][0] in scope.keys:
            return Reading(scope.name, pairs[0][1], value, item)
    return None


def _windowed(item: Any) -> bool:
    return str(getattr(item, "summary", "") or "").startswith(readings._WINDOW_SCOPE)


def _readings(items: Iterable[Any], read) -> List[Reading]:
    return [r for r in (read(it) for it in items if getattr(it, "kind", "measured") == "measured"
                        and getattr(it, "confirmed", True)) if r is not None]


def limit_readings(items: Iterable[Any]) -> List[Reading]:
    return _readings(items, limit_reading)


def pairs(items: Sequence[Any]) -> Tuple[Tuple[Any, Any], ...]:
    """(合计用量, 上限) 两条读数:同一口径、同一对象,用量不小于上限。按台账顺序,先列较晚的用量读数。"""
    rows = list(items)
    limits = limit_readings(rows)
    found = [(u.item, lim.item) for u in reversed(_readings(rows, usage_reading)) for lim in limits
             if (u.scope, u.target) == (lim.scope, lim.target) and u.value >= lim.value]
    return tuple(found)


def closes(item: Any, chain: Sequence[Any], items: Sequence[Any], timely: Callable[[Any], bool]) -> bool:
    """这条是一对(合计, 上限)之一,两条都在 chain 里,合计那条时间吻合(timely 由证据门给)。只引其中一条不算。"""
    cited = {getattr(it, "id", "") for it in chain}
    return any(getattr(item, "id", "") in (usage.id, limit.id) and {usage.id, limit.id} <= cited and timely(usage)
               for usage, limit in pairs(items))


def target_object(usage: Any, limit: Any) -> str:
    """组合的 primary_object:合计那一行的对象(只有这一列);实例口径的合计不挂对象,用上限那条的对象。"""
    for item in (usage, limit):
        objects = getattr(item, "objects", ()) or ()
        if objects:
            return str(objects[0])
    return INSTANCE


def total_steps(items: Sequence[Any]) -> Tuple[TotalStep, ...]:
    """有库级 / 账号级上限读数、台账里没有同一对象的合计用量时的下一步(实例口径的合计由首诊记,不在这里提)。"""
    rows = list(items)
    usages = {(u.scope, u.target) for u in _readings(rows, usage_reading)}
    latest = {(lim.scope, lim.target): lim for lim in limit_readings(rows)
              if lim.scope != INSTANCE and (lim.scope, lim.target) not in usages}      # 同一对象取了几次时只提最近那条
    return tuple(_step(lim, rows) for lim in latest.values())


def _scope(name: str) -> Scope:
    return next(scope for scope in SCOPES if scope.name == name)


def _parts(lim: Reading, rows: Sequence[Any]) -> List[Any]:
    """同一对象按更细维度拆开的白名单行(对象里有这一列、还有别的列,数的是此刻的连接数),最近那次取数的。"""
    scope = _scope(lim.scope)
    found = [it for it in rows if readings.is_wl(it) and _USAGE.match(str(it.metric or ""))
             and not cumulative.is_counter(str(it.metric)) and not _windowed(it) and len(object_pairs(it)) > 1
             and any(value == lim.target for _name, value in _keyed(it, scope))]
    if not found:
        return []
    last = readings._run_key(found[-1])
    return [it for it in found if readings._run_key(it) == last]


def _step(lim: Reading, rows: Sequence[Any]) -> TotalStep:
    parts = _parts(lim, rows)
    bare = TotalStep(lim.item, lim.scope, lim.target)
    if not parts:
        return bare
    first = parts[0]
    entry = _ENTRY_NO.search(str(first.category or ""))
    overview = next((it for it in rows if readings._run_key(it) == readings._run_key(first)
                     and it.metric == readings.WL_OVERVIEW), None)
    column = _summed_column(str(first.metric), overview)
    if not (entry and column):
        return bare
    key = _keyed(first, _scope(lim.scope))[0][0]
    return TotalStep(lim.item, lim.scope, lim.target, entry.group(1), key, column, str(first.metric), overview,
                     tuple(parts))


def _summed_column(alias: str, overview: Any) -> str:
    """合计要对原始行的哪一列求和:那次取数本地再加工里 sum(列) AS 别名 的列,count(*) 为 "*";
    没有本地再加工时就是这列本身;再加工的 SQL 被截短、又找不到这个别名时认不出,为空串(不猜)。"""
    found = _LOCAL_SQL.search(str(getattr(overview, "summary", "") or ""))
    if not found:
        return alias
    sql = found.group(1)
    for func, column, name in _AGGREGATE.findall(sql):
        if name.lower() == alias.lower():
            return "*" if column == "*" or func.lower() == "count" else column
    return "" if sql.endswith("…") else alias


def total_sql(step: TotalStep) -> str:
    """按该对象过滤并分组求合计的本地再加工 SQL(SQLite 语法,表名 t);对象名取自台账,单引号转义。"""
    total = "count(*)" if step.column == "*" else "sum(%s)" % step.column
    target = step.target.replace("'", "''")
    return "SELECT %s, %s AS %s FROM t WHERE %s = '%s' GROUP BY %s" % (
        step.key, total, step.alias, step.key, target, step.key)
