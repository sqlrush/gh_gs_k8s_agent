"""按脚本的 params 声明构造参数值。

取值分三层:先按参数名给一个通用值(COMMON),需要「真实存在」的取值(快照号、pid、unique_sql_id、
节点名、时间窗口)从库里现查(discover → FACT_KEYS),个别脚本同名参数语义不同的再单独覆盖(OVERRIDES)。
所有取值都是字符串 —— 接口二的取值一律按字符串传,类型校验在 placeholder.render 里做。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence

TABLES = ("orders", "customers", "order_hist")

COMMON: Dict[str, str] = {
    "limit": "50", "top": "10", "hours": "24", "days": "7", "threshold_ms": "0",
    "min_rows": "0", "min_pages": "0", "min_bytes": "0", "per_session": "3",
    "names": ",".join("'%s'" % t for t in TABLES),
    "tables": "'orders','customers'", "columns": "'customer_id','status','id'",
    "schema": "app", "schemas": "'app','public'", "relname": "orders",
    "schema_filter": "('pg_catalog','information_schema')",
    "name": "proc_settle", "package": "", "datname": "coredb", "scope": "node",
    "order": "total_elapse_time DESC",
    "sql": "SELECT o.id, o.amount, c.name FROM app.orders o JOIN app.customers c ON c.id = o.customer_id "
           "WHERE o.customer_id = 42 ORDER BY o.amount DESC LIMIT 10",
}

# 参数名 → discover() 结果里的键
FACT_KEYS: Dict[str, str] = {
    "b": "snap_b", "e": "snap_e", "begin": "snap_b", "end": "snap_e", "snap": "snap_e",
    "begin_snap": "snap_first", "end_snap": "snap_e",
    "base_b": "snap_base_b", "base_e": "snap_base_e", "cur_b": "snap_b", "cur_e": "snap_e",
    "begin_time": "t_begin", "end_time": "t_end",
    "pid": "pid_waiter", "sid": "sid", "sql_id": "sql_id_active", "node": "node_name",
}

# 包内过程:定位 / 取定义时包名列才有非空取值(独立过程 proc_settle 的包名列是 NULL)
_PKG_SEARCH = {"name": "bump", "package": "billing"}
_PKG_DEF = {"name": "bump", "package": "pkg_billing"}

# 同名参数在个别脚本里指的不是同一种东西;另有几条为了让取值样例更全而换参数
OVERRIDES: Dict[str, Dict[str, str]] = {
    "diag.table_impact": {"names": ",".join(TABLES)},           # 逗号分隔、不带引号
    "topproc.top_procs": {"order": "s.total_time DESC"},
    "lockwait.root_clues": {"pid": "@pid_holder"},             # 阻塞链的根
    "diag.xact_rollback_risk": {"pid": "@pid_holder"},
    "explain.runtime_plan": {"pid": "@pid_longq"},             # 运行中的长查询
    "explain.runtime_plan_int4": {"pid": "@pid_longq"},
    "explain.session_by_pid": {"pid": "@pid_longq"},
    "procinfo.locate_search": _PKG_SEARCH, "proctune.locate_search": _PKG_SEARCH,
    "procinfo.proc_def": _PKG_DEF, "proctune.proc_def": _PKG_DEF,
    "vacuum.table_freeze_age": {"limit": "500"},               # 分区行排在后面,放宽才录得到 partition_name
}

_SID_SQL = """
SELECT h.unique_query_id
  FROM dbe_perf.statement_history h
 WHERE h.db_name = 'coredb' AND h.query NOT LIKE '/* missing SQL statement%' {extra}
 GROUP BY h.unique_query_id
 ORDER BY max(CASE WHEN h.query ILIKE '%join%' THEN 1 ELSE 0 END) DESC, count(*) DESC
 LIMIT 1
"""
_SID_FILTERS = (
    "AND length(h.query_plan) > 0"
    " AND EXISTS (SELECT 1 FROM dbe_perf.statement s WHERE s.unique_sql_id = h.unique_query_id)"
    " AND EXISTS (SELECT 1 FROM snapshot.snap_summary_statement t WHERE t.snap_unique_sql_id = h.unique_query_id)",
    "AND EXISTS (SELECT 1 FROM dbe_perf.statement s WHERE s.unique_sql_id = h.unique_query_id)",
    "",
)


def _one(cur, sql: str) -> Optional[Any]:
    cur.execute(sql)
    row = cur.fetchone()
    return row[0] if row else None


def _snapshots(cur) -> Dict[str, str]:
    cur.execute("SELECT snapshot_id FROM snapshot.snapshot WHERE end_ts IS NOT NULL ORDER BY snapshot_id")
    ids = [int(r[0]) for r in cur.fetchall()]
    if len(ids) < 2:
        raise RuntimeError("可用的 WDR 快照不足两个(%s),wdr 类脚本没法录" % ids)
    base = ids[-3:-1] if len(ids) >= 3 else ids[-2:]
    return {"snap_first": str(ids[max(0, len(ids) - 3)]), "snap_b": str(ids[-2]), "snap_e": str(ids[-1]),
            "snap_base_b": str(base[0]), "snap_base_e": str(base[1]), "snap_all": ",".join(map(str, ids))}


def _sid(cur) -> str:
    for extra in _SID_FILTERS:
        found = _one(cur, _SID_SQL.format(extra=extra))
        if found is not None:
            return str(found)
    found = _one(cur, "SELECT unique_sql_id FROM dbe_perf.statement ORDER BY n_calls DESC LIMIT 1")
    return str(found if found is not None else 0)


def discover(pg_conn, sessions: Mapping[str, Mapping[str, Any]]) -> Dict[str, str]:
    """现查需要「真实存在」的取值。sessions 是 Background.sessions() 的结果。"""
    facts: Dict[str, str] = {}
    with pg_conn.cursor() as cur:
        facts.update(_snapshots(cur))
        cur.execute("SELECT to_char(now() - interval '1 hour', 'YYYY-MM-DD HH24:MI:SS'), "
                    "to_char(now() + interval '10 minutes', 'YYYY-MM-DD HH24:MI:SS')")
        facts["t_begin"], facts["t_end"] = cur.fetchone()
        facts["node_name"] = str(_one(cur, "SHOW pgxc_node_name"))
        facts["sid"] = _sid(cur)
        facts["db_version"] = str(_one(cur, "SELECT version()"))

    def pick(app: str, field: str) -> str:
        info = sessions.get(app)
        if not info or info.get(field) is None:
            raise RuntimeError("后台会话 %s 不在(或没有 %s),pid 类参数没法取真实值" % (app, field))
        return str(info[field])

    facts["pid_waiter"] = pick("rb-waiter1", "pid")
    facts["pid_holder"] = pick("rb-holder", "pid")
    facts["pid_longq"] = pick("rb-longq", "pid")
    facts["sql_id_active"] = pick("rb-longq", "unique_sql_id")
    return facts


def _resolve(raw: str, facts: Mapping[str, str]) -> str:
    return facts[raw[1:]] if raw.startswith("@") else raw


def values_for(script_name: str, keys: Sequence[str], facts: Mapping[str, str]) -> Dict[str, str]:
    """按声明顺序给每个参数一个取值;声明了没法给值的参数名直接报错(新脚本加了新参数名时要来这里补)。"""
    override = OVERRIDES.get(script_name, {})
    out: Dict[str, str] = {}
    missing: List[str] = []
    for key in keys:
        if key in override:
            out[key] = _resolve(override[key], facts)
        elif key in FACT_KEYS:
            out[key] = facts[FACT_KEYS[key]]
        elif key in COMMON:
            out[key] = COMMON[key]
        else:
            missing.append(key)
    if missing:
        raise KeyError("脚本 %s 的参数 %s 没有取值规则,在 bl_params.py 里补上" % (script_name, ", ".join(missing)))
    return out
