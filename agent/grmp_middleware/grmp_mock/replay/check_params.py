"""一致性检查用:按脚本的 params 声明,从世界此刻的样子构造一组「真实存在」的参数值。

取值分三层(同 baseline/bl_params.py 的思路,但从回放的 State 现取,不连库):
  1. 通用值(COMMON):limit、top、天数等;
  2. 事实值(facts):快照号、时间窗、pid、unique_sql_id、表名、列名、过程名、节点名;
  3. 个别脚本同名参数语义不同的覆盖(OVERRIDES,值以 @ 开头的指向事实值)。
所有取值都是字符串(接口二按字符串传,类型校验在 placeholder.render 里做)。
"""
from __future__ import annotations

import json
import re
from typing import Dict, List, Mapping, Optional, Tuple

from .model import sqlplan_sqltext as sqltext
from .state import State

TIME_FMT = "%Y-%m-%d %H:%M:%S"
_NUMERIC = re.compile(r"^(int|integer|bigint|smallint|tinyint|numeric|decimal|number|float|double|real|serial)", re.I)
_DATE = re.compile(r"^(date|timestamp)", re.I)

COMMON: Dict[str, str] = {
    "limit": "50", "top": "10", "hours": "24", "days": "7", "threshold_ms": "1000", "min_rows": "0",
    "min_pages": "0", "min_bytes": "0", "per_session": "3", "active_only": "true", "scope": "node",
    "order": "total_elapse_time DESC", "sort_col": "backend_start",
    "schema_filter": "('pg_catalog','information_schema')",
}

FACT_KEYS: Dict[str, str] = {
    "b": "snap_b", "e": "snap_e", "begin": "snap_b", "end": "snap_e", "snap": "snap_e", "cur_b": "snap_b",
    "cur_e": "snap_e", "begin_snap": "snap_day", "end_snap": "snap_e", "base_b": "snap_base_b",
    "base_e": "snap_base_e", "begin_time": "t_begin", "end_time": "t_end", "pid": "pid_waiter", "sid": "sid",
    "sql_id": "sql_id_active", "node": "node_name", "datname": "datname", "names": "names_quoted",
    "tables": "tables_quoted", "columns": "columns_quoted", "relname": "relname", "schema": "schema",
    "schemas": "schemas_quoted", "name": "proc_name", "package": "package", "sql": "explain_sql",
    "username": "username",
}

OVERRIDES: Dict[str, Dict[str, str]] = {
    "diag.table_impact": {"names": "@names_bare"},             # 逗号分隔、不带引号
    "topproc.top_procs": {"order": "s.total_time DESC"},
    "lockwait.root_clues": {"pid": "@pid_holder"},             # 阻塞链的根
    "diag.xact_rollback_risk": {"pid": "@pid_holder"},
    "explain.runtime_plan": {"pid": "@pid_longq"},             # 运行中的长查询
    "explain.runtime_plan_int4": {"pid": "@pid_longq"},
    "explain.session_by_pid": {"pid": "@pid_longq"},
    # 分钟级走势:一小时 × 十几种等待 / 前 10 条语句,50 行不够;给到拐点模块的取法(2000 行)才能逐分钟互相对
    "diag.asp_app_series": {"limit": "2000"},
    "diag.asp_wait_series": {"limit": "2000"},
    "diag.asp_sql_series": {"limit": "2000"},
    "diag.stmt_hist_series": {"limit": "2000"},
}
SERIES_LIMIT = 2000


def _snap_facts(st: State) -> Dict[str, str]:
    snaps = st.snapshots()
    if len(snaps) < 2:
        return {}
    e, b = snaps[-1], snaps[-2]
    day = next((s for s in snaps if s.t >= e.t - 86400 + 1), snaps[0])
    base = [s for s in snaps if s.t <= b.t - 86400 + 1]
    out = {"snap_b": str(b.id), "snap_e": str(e.id), "snap_day": str(day.id)}
    if len(base) >= 2:
        out.update(snap_base_b=str(base[-2].id), snap_base_e=str(base[-1].id))
    else:
        out.update(snap_base_b=str(b.id), snap_base_e=str(e.id))
    return out


def _session_facts(st: State) -> Dict[str, str]:
    out: Dict[str, str] = {}
    sessions = [v for v in st.sessions if v.kind != "self"]
    graph = st.locks
    waiting = graph.waiting()
    if waiting:
        out["pid_waiter"] = str(waiting[0].pid)
        root = waiting[0]
        for _ in range(16):                                   # 沿阻塞链走到根(防环)
            nxt = graph.blocker(root)
            if nxt is None or nxt.pid == root.pid:
                break
            root = nxt
        out["pid_holder"] = str(root.pid)
    active = sorted((v for v in sessions if v.active and v.query_start is not None and v.sql_id),
                    key=lambda v: v.query_start)
    if active:
        out.setdefault("pid_waiter", str(active[0].pid))
        out.setdefault("pid_holder", str(active[0].pid))
        out["pid_longq"] = str(active[0].pid)
        out["sql_id_active"] = str(active[0].sql_id)
    # 没有活跃业务会话(如备库):退到任一会话,再退到 GRMP 自己这一条 —— pid 是必填参数,总要给一个真实存在的
    anyone = str(min(sessions, key=lambda v: v.pid).pid) if sessions else str(st.self_view.pid)
    for key in ("pid_waiter", "pid_holder", "pid_longq"):
        out.setdefault(key, anyone)
    users = sorted({v.user for v in sessions if v.kind == "pool" and v.user})
    if users:
        out["username"] = users[0]
    return out


def _sql_facts(st: State) -> Dict[str, str]:
    out: Dict[str, str] = {}
    recs = st.statement_history(st.t - 86400, st.t)
    if recs:
        counts: Dict[int, int] = {}
        for r in recs:
            counts[r.sql_id] = counts.get(r.sql_id, 0) + 1
        out["sid"] = str(max(counts, key=lambda k: (counts[k], k)))
    else:
        top = max(st.sqls, key=lambda s: st.sql_window(s, "ms", st.t - 3600, st.t), default=None)
        if top is not None:
            out["sid"] = str(top.id)
    calls = lambda s: st.sql_window(s, "calls", st.t - 3600, st.t)
    selects = [s for s in st.sqls if s.kind == "select" and s.text and s.tables]
    plain = [s for s in selects if not sqltext.placeholders(s.text)]
    if plain:
        out["explain_sql"] = max(plain, key=calls).text
    elif selects:                                          # 业务 SQL 全是参数化的:取调用最多的那条,$n 换成样例常量
        out["explain_sql"] = _with_literals(st, max(selects, key=calls).text)
    return out


def _literal(col_type: str) -> str:
    if _NUMERIC.match(col_type):
        return "1"
    return "'2026-01-01'" if _DATE.match(col_type) else "'X1'"


def _with_literals(st: State, text: str) -> str:
    """参数化 SQL 的 $n 按所比较列的类型换成常量(数值 1、日期 '2026-01-01'、其余 'X1');认不出比较列的给 '1'
    (未定类型的字面量,真库会按列类型转换)。技能送去 EXPLAIN 的就是这种带样例值的文本。"""
    shape = sqltext.shape(text)
    tables = {r.alias: r.name for r in shape.tables}
    types: Dict[str, str] = {}
    for p in shape.preds:
        if not p.rhs.startswith("$"):
            continue
        name = tables.get(p.alias) or (shape.tables[0].name if len(shape.tables) == 1 else "")
        tb = st.model.catalog.table(name) if name else None
        col = next((c[1] for c in (tb.columns if tb else []) if c[0].lower() == p.column.lower()), "")
        types.setdefault(p.rhs, _literal(str(col)) if col else "'1'")
    return re.sub(r"\$(\d+)\b", lambda m: types.get(m.group(0), "'1'"), text)


def _catalog_facts(st: State) -> Dict[str, str]:
    tables = sorted((t for t in st.model.catalog.tables if t.db == st.model.catalog.default_db and t.columns),
                    key=lambda t: (-t.heap.value(st.t), t.qualified))
    if not tables:
        return {}
    picked = tables[:3]
    bare = [t.name for t in picked]
    first = picked[0]
    schema, rel = first.schema, first.name
    cols = [c[0] for c in first.columns][:3]
    out = {"names_quoted": ",".join("'%s'" % n for n in bare), "names_bare": ",".join(bare),
           "tables_quoted": ",".join("'%s'" % n for n in bare[:2]), "relname": rel, "schema": schema,
           "schemas_quoted": ",".join("'%s'" % x for x in sorted({t.schema for t in picked}))}
    if cols:
        out["columns_quoted"] = ",".join("'%s'" % c for c in cols)
    procs = st.model.doc.section("procedures") or []
    if procs:
        pschema, _, pname = str(procs[0].get("name", "")).rpartition(".")
        out.update(proc_name=pname, package="")
        out.setdefault("schema", pschema or schema)
    return out


def facts(st: State) -> Dict[str, str]:
    out = {"t_begin": st.local(st.t - 3600).strftime(TIME_FMT), "t_end": st.now.strftime(TIME_FMT),
           "node_name": st.inst.node_name, "datname": st.model.catalog.default_db}
    for part in (_snap_facts, _session_facts, _sql_facts, _catalog_facts):
        out.update(part(st))
    if st.is_standby:
        # 备库上没有业务 SQL 与语句历史:SQL 类的取值(sid、可解释的 SQL、用户名)取主库同一时刻的
        prim = st.model.doc.primary().name
        pst = State(st.model, prim, st.t, st.db, st.local)
        for k, v in dict(_sql_facts(pst), **_session_facts(pst)).items():
            out.setdefault(k, v)
    out.setdefault("sql_id_active", out.get("sid", "0"))
    return out


def params_for(script: str, declared: List[str], fx: Mapping[str, str]) -> Dict[str, str]:
    """这条脚本该带的参数(只给声明了的;取不到事实值的参数不给,由脚本自己的默认值兜底)。"""
    over = OVERRIDES.get(script, {})
    out: Dict[str, str] = {}
    for key in declared:
        raw: Optional[str] = over.get(key)
        if raw is None:
            raw = COMMON.get(key)
        if raw is None and key in FACT_KEYS:
            raw = "@" + FACT_KEYS[key]
        if raw is not None and raw.startswith("@"):
            raw = fx.get(raw[1:])
        if raw is not None:
            out[key] = raw
    return out


# -- 管控 API(v1.7.0)----------------------------------------------------------------
# 取值同样分三层:通用值(API_COMMON)、事实值(api_facts:实例 / 节点 ID、SQL 编号、模板、任务、备份、巡检记录 …)、
# 个别接口的覆盖(API_OVERRIDES,可以补可选参数)。登记了时间窗的接口给起止(到此刻为止的一段)。
# 同一接口要换几组取值各跑一次的(告警的激活 / 历史、监控指标超过一次 100 个的上限)在 API_VARIANTS 里。
# 有意要平台报错的(查不存在的 WDR 任务、恢复任务、租户、没有容灾时的容灾监控)在 check_api.EXPECTED_ERRORS 里登记。

API_WINDOW_S = 3600.0                 # 时间窗默认最近 1 小时
API_WIDE_WINDOW_S = 86400.0           # 慢 SQL、任务、备份、巡检、操作日志这类稀疏记录取最近 24 小时
API_WIDE = ("slowsql", "task.list", "backup.", "inspection.", "audit.", "wdr.", "asp.", "ffic.")
MISSING_ID = "0" * 32                 # 平台上肯定不存在的 32 位 ID
MAX_LIST = 100                        # api_entry.MAX_LIST:列表参数一次最多 100 项

API_COMMON: Dict[str, str] = {
    "limit": "10", "offset": "0", "page_size": "10", "threshold": "1", "key": "BackupSet", "plugin_name": "postgis",
    "db_name": "coredb", "type": "default", "disaster_type": "stream", "entity_type": "dr",
    "pdb_id": MISSING_ID + "po08", "job_id": MISSING_ID, "is_active": "true", "is_convergence": "false",
}

API_FACT_KEYS: Dict[str, str] = {
    "instance_id": "instance_id", "body_instance_id": "instance_id", "node_id": "node_id", "node_ids": "node_ids",
    "component_id": "component_id", "sql_id": "sql_id", "config_id": "config_id", "source_id": "config_default",
    "target_id": "config_id", "id": "job", "host_id": "host_id", "record_id": "record_id",
    "inspection_id": "inspection_task", "date": "date", "entity_id": "dr_relation", "metric_names": "metrics_0",
}

API_OVERRIDES: Dict[str, Dict[str, str]] = {
    "api.tpops.topsql.list": {"offset": "1"},                       # 页码,从 1 起
    "api.gaussdb.resource.pools": {"type": "query_class"},
    "api.gaussdb.slowsql.detail": {"sql_id": "@slow_sql_id"},
    "api.tpops.slowsql.detail": {"sql_id": "@slow_sql_id"},
    "api.tpops.db.relation_locks": {"name": "coredb"},
    "api.tpops.monitor.metric_groups": {"name": "@group_names"},
    "api.tpops.backup.detail": {"backup_id": "@backup_id"},
}

API_VARIANTS: Dict[str, Tuple[Dict[str, str], ...]] = {
    "api.tpops.alarm.records": ({"is_active": "false"}, {"is_active": "false", "is_convergence": "true"}),
    "api.tpops.monitor.metrics": ({"metric_names": "@metrics_1"},),
}


def _api_sql_facts(st: State, nodes: Tuple[str, ...]) -> Dict[str, str]:
    from .model import platform_sql
    rows = platform_sql.top_sql(st, st.t - API_WINDOW_S, st.t, nodes)
    top = str(rows[0].sql_id) if rows else (str(st.sqls[0].id) if st.sqls else "0")
    groups = platform_sql.slow_groups(st, nodes, st.t - API_WIDE_WINDOW_S, st.t, 1)
    return {"sql_id": top, "slow_sql_id": str(groups[0].sql_id) if groups else top}


def _api_record_facts(st: State) -> Dict[str, str]:
    from .model import platform_backup, platform_changes, platform_inspect
    from .model import platform_nodes as pn
    from .projectors import api_dr
    tasks = platform_changes.tasks_at(st, st.t)
    backups = platform_backup.backups_at(st, st.t)
    runs = platform_inspect.runs_at(st, st.t)
    dr = pn.spec(st).dr
    default, custom = platform_changes.templates(st)
    return {"job": tasks[0].job_id if tasks else MISSING_ID, "config_id": custom.config_id,
            "config_default": default.config_id, "inspection_task": platform_inspect.task_id(st),
            "record_id": runs[0].record_id if runs else MISSING_ID,
            "backup_id": max(backups, key=lambda b: b.start).key if backups else MISSING_ID,
            "dr_relation": api_dr.relation_id(st, dr) if dr is not None else MISSING_ID}


def _real(st: State, rt=None):
    from .check_clock import RealTime
    return rt if rt is not None else RealTime.of_state(st)


def api_facts(st: State, rt=None) -> Dict[str, str]:
    """管控 API 的事实值(平台口径,与调用方连在哪个实例上无关)。时间按产品口径的真实时刻(check_clock.RealTime)。"""
    from .model import platform_metric_table as mt
    from .model import platform_nodes as pn
    ids = pn.ids(st)
    nodes = sorted(ids.nodes, key=lambda n: n.role != "master")
    metrics = sorted(mt.METRICS)
    out = {"instance_id": ids.instance_id, "node_id": nodes[0].node_id, "component_id": nodes[0].node_name,
           "node_ids": json.dumps([n.node_id for n in nodes]), "host_id": pn.host_id(st, nodes[0].node_name),
           "date": _real(st, rt).utc_date(st.t), "group_names": json.dumps(list(mt.GROUP_ORDER)),
           "metrics_0": json.dumps(metrics[:MAX_LIST]), "metrics_1": json.dumps(metrics[MAX_LIST:2 * MAX_LIST])}
    out.update(_api_sql_facts(st, pn.node_tuple(st)))
    out.update(_api_record_facts(st))
    return out


def _window_value(rt, key: str, kind: str, at: float) -> str:
    """时间窗的起止照产品的写法给真实时刻(不用回放的 platform_time,检查才查得出回放把显示钟点当真实时刻)。"""
    if key.endswith("_utc"):
        return rt.iso_ms_z(at)
    return str(rt.epoch_ms(at)) if kind == "EPOCH_MS" else rt.iso_z(at)


def _api_window(st: State, entry, rt=None) -> Dict[str, str]:
    if entry.max_window_hours is None:
        return {}
    wide = any(w in entry.name for w in API_WIDE)
    span = min(entry.max_window_hours * 3600.0, API_WIDE_WINDOW_S if wide else API_WINDOW_S)
    out = {}
    for key, at in zip(entry.window, (st.t - span, st.t)):
        p = entry.param(key)
        if p is not None:
            out[key] = _window_value(_real(st, rt), key, p.type, at)
    return out


def _resolve(raw: Optional[str], fx: Mapping[str, str]) -> Optional[str]:
    return fx.get(raw[1:]) if raw is not None and raw.startswith("@") else raw


def api_params(entry, fx: Mapping[str, str], st: State, extra: Mapping[str, str] = None, rt=None) -> Dict[str, str]:
    """这个管控 API 的一组取值:必填参数全给,覆盖表里的可选参数也给,登记了时间窗的给起止;
    取不到的必填参数不给(由调用报参数错误暴露出来)。extra 是 API_VARIANTS 的一组改动。"""
    over = dict(API_OVERRIDES.get(entry.name, {}), **(extra or {}))
    out: Dict[str, str] = {}
    for p in entry.params:
        raw = over.get(p.key)
        if raw is None and p.required:
            raw = API_COMMON.get(p.key)
            if raw is None and p.key in API_FACT_KEYS:
                raw = "@" + API_FACT_KEYS[p.key]
        value = _resolve(raw, fx)
        if value is not None:
            out[p.key] = value
    out.update(_api_window(st, entry, rt))
    return out


def api_param_sets(entry, fx: Mapping[str, str], st: State, rt=None) -> List[Dict[str, str]]:
    """一致性检查对这个接口要跑的几组取值(第一组是通用取值)。"""
    return [api_params(entry, fx, st, None, rt)] + [api_params(entry, fx, st, v, rt)
                                                    for v in API_VARIANTS.get(entry.name, ())]
