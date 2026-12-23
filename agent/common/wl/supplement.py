"""技能内置的同库替代查询。只按固定映射选取已登记的宽口径脚本。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Optional

from .. import session
from ..env_profile.store import instance_key_of
from ..grmp import stale
from ..grmp.errors import QueryError
from . import budget, catalog, clock, localdefs, params, runcache, settings, sqlparse

_SOURCES = {"vacuum.dead_tuples": "adhoc.user_tables", "topproc.top_procs": "adhoc.user_functions"}


@dataclass(frozen=True)
class Supplement:
    source: str
    database: str
    note: str
    rows: Optional[list] = None
    attempted: bool = False


def fetch(runner: Any, primary: str) -> Supplement:
    return _fetch(runner, _SOURCES[primary], routed=True)


# 仅在对应的主脚本未登记或格式失配时使用。宽口径结果只在清理技能内投影。
_VACUUM_AUX = {
    "vacuum.autovac_settings": "adhoc.settings",
    "vacuum.autovac_workers": "adhoc.activity",
    "vacuum.oldest_xmin": "adhoc.activity",
    "lockwait.chain": "adhoc.thread_wait",
    "vacuum.bloat_estimate": "adhoc.table_sizes",
}


def vacuum_aux(runner: Any, primary: str) -> Supplement:
    name = _VACUUM_AUX[primary]
    return _fetch(runner, name, routed=name == "adhoc.table_sizes")


def server_settings(runner: Any) -> Supplement:
    return _fetch(runner, "adhoc.settings", routed=False)


def database_ids(runner: Any) -> Supplement:
    return _fetch(runner, "adhoc.database", routed=False)


def asp_window(runner: Any, begin: str, end: str) -> Supplement:
    return _fetch(runner, "adhoc.asp_window", routed=False, begin=begin, end=end)


def rank_limit(name: str, cap: int) -> str:
    note = "已到 %d 行上限，结果可能截断，排名仅限返回范围，不能代表全库。" % cap
    if name == "adhoc.user_tables":
        note += ("该清单先按活元组数降序取表，再在入选表中按死元组数排序。"
                 "活元组少但死元组多的表可能漏选，不能据此判断全库死元组最多的表。")
    return note


def _fetch(runner: Any, name: str, *, routed: bool, begin: str = "", end: str = "") -> Supplement:
    """在业务库按 dbName 路由。历史采样与库号对照只允许在 postgres 取。"""
    client = getattr(runner, "client", None)
    target = getattr(client, "target_db", "") or ""
    cfg = settings.load()

    attempted = False

    def unavailable(reason: str) -> Supplement:
        prefix = "业务库未核实。" if routed else ""
        return Supplement(name, target, "%s%s 未能补查，%s" % (prefix, name, reason), attempted=attempted)

    refusal = cfg.refusal("run")
    if refusal:
        return unavailable(refusal)
    if not target and name != "adhoc.settings":
        return unavailable("请带 --database 指定业务库并确认登录结果")
    if not hasattr(client, "operations"):
        return unavailable("当前连接没有可核对的脚本清单")
    ledger = ""
    who = session.selected() or os.environ.get(session.ENV_HANDLE, "")
    key = instance_key_of(client.data_ip, target)
    if cfg.inspect:
        from . import inspect_scope
        try:
            ledger = inspect_scope.active("", who, key)
        except ValueError as exc:
            return unavailable(str(exc))
    try:
        ops = [op for op in client.operations() if op.name == name]
        if not ops:
            return unavailable("请向中间件管理员申请登记该只读脚本")
        if len(ops) != 1 or not ops[0].id or bool(client.routes(name)) != routed:
            return unavailable("请核对条目唯一性和 dbName 切库声明")
        local = localdefs.local_defs()
        entry = catalog.build(ops, cfg, local=local, owners={}).entries[0]
        # 同名脚本若返回了不匹配的正文，即使缺少参数占位也不能当成合法前缀。
        listed = (ops[0].cmd or "").strip()
        if (entry.origin != catalog.ADHOC or not entry.runnable or not entry.sql
                or (listed and not sqlparse.normalize(local[name].sql).startswith(sqlparse.normalize(listed)))
                or sqlparse.normalize(entry.sql) != sqlparse.normalize(local[name].sql)):
            return unavailable("无法确认与本地只读定义一致，请核对脚本版本")
        cap = min(cfg.max_rows, 1000)
        supplied = {} if name in ("adhoc.database", "adhoc.settings") else {"limit": str(cap)}
        if begin or end:
            supplied.update(begin_time=begin, end_time=end)
        values = params.validate(entry.params, supplied, target_db=target if routed else "", adhoc=True)
        if (routed and values.get("dbName") != target) or (not routed and "dbName" in values):
            return unavailable("无法确认目标库")
        if cfg.inspect:
            try:
                inspect_scope.active(ledger, who, key)
            except ValueError as exc:
                return unavailable(str(exc))
        scope = runcache.reading_scope(who, key) if routed and not cfg.inspect else ""
        cached = runcache.load(scope, entry.id, name, values) if scope else None
        if cached is not None:
            rows, fetched = cached
        else:
            budget.reserve(budget.load(who, ledger, cfg.budget, instance_key=key), "run")
            attempted = True
            rows = client.invoke_id(entry.id, values)
    except (budget.BudgetExceeded, params.ParamProblem, QueryError, OSError) as exc:
        return unavailable(str(exc).splitlines()[0][:240] if str(exc) else "取数失败")
    if stale.java_columns(rows):
        return unavailable("返回列格式不兼容，请核对中间件登记版本")
    if not routed:
        return Supplement(name, target, "已到返回上限，结果可能截断。" if len(rows) >= cap else "", rows[:cap], attempted)
    note = "已改用 %s 查询业务库「%s」。" % (name, target)
    if cached is not None:
        note += "复用本次提问 %s 已取回的读数，未再次请求。" % fetched
    elif scope:
        when, basis = clock.now()
        runcache.save(scope, entry.id, name, values, list(rows[:cap]), when + "（" + basis + "）")
    if len(rows) >= cap:
        note += rank_limit(name, cap)
    return Supplement(name, target, note, rows[:cap], attempted)
