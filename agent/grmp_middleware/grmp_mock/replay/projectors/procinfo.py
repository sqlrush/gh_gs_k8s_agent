"""过程定位与源码:procinfo.* 与 proctune.* 的同名脚本(两个技能各注册一份、SQL 同体,这里共用一个投影)。

数据来源:
  - 过程、包、源码:世界的 procedures 一节(model/proc_world.py;统一环境的默认见 _base/proc.yaml),
    只出本库(dbName)里、此刻已建好的;prosrc / 形参 / ADM_SOURCE 的写法见 model/proc_text.py。
  - schema:系统 schema + 本库表与过程所在的 schema(model/proc_catalog.py);采集账号是系统管理员,USAGE 恒为 1
    (登录探针 BODY_PROBE 查的 pg_catalog 一定有、usage 为 1)。
  - key_gucs:与 config.settings 同一份参数表(model/env_params.session_rows,本条脚本所在库、采集账号)。
  - locate_context:当前库(脚本在哪个库跑)、采集账号、pg_database 里非模板库。
"""
from __future__ import annotations

from typing import Any, Dict, List

from ..model import env_params, proc_catalog, proc_text
from ..model.proc_world import Proc
from . import projector
from ._util import p_str

KEY_GUCS = ("work_mem", "maintenance_work_mem", "shared_buffers", "effective_cache_size", "random_page_cost",
            "seq_page_cost", "cpu_tuple_cost", "cpu_index_tuple_cost", "cpu_operator_cost", "block_size", "query_dop",
            "max_parallel_workers_per_gather", "from_collapse_limit", "join_collapse_limit", "geqo_threshold",
            "default_statistics_target")
PROC_DEF_LIMIT = 5
SEARCH_LIMIT = 40
SOURCE_LIMIT = 20001


def _compat(st) -> str:
    db = st.model.catalog.database(st.db)
    return db.compat if db else "A"


@projector("procinfo.key_gucs", "proctune.key_gucs")
def key_gucs(st, params):
    rows = [r for r in env_params.session_rows(st, st.t, st.db) if r.name in KEY_GUCS]
    return [{"name": r.name, "setting": r.setting, "unit": r.unit or ""} for r in sorted(rows, key=lambda r: r.name)]


@projector("procinfo.locate_context", "proctune.locate_context")
def locate_context(st, params):
    dbs = sorted(proc_catalog.user_databases(st))
    return [{"db": st.db, "usr": st.model.identity.grmp_user, "databases": ", ".join(dbs) if dbs else None}]


@projector("procinfo.locate_schema", "proctune.locate_schema")
def locate_schema(st, params):
    schema = p_str(params, "schema")
    if schema not in proc_catalog.schemas_in(st):
        return []
    return [{"nspname": schema, "usage": 1}]


def _search_rows(st, name: str, package: str) -> List[Dict[str, Any]]:
    procs = proc_catalog.procs_in(st)
    rx = proc_catalog.like_regex("%" + name.lower() + "%")
    rows = [{"kind": "proc", "nspname": p.schema, "pkgname": p.package, "proname": p.name} for p in procs
            if rx.match(p.name.lower()) and not proc_catalog.is_system_schema(p.schema)]
    if package:                                  # COALESCE(length(''), 0) > 0:A 兼容库里 '' 即 NULL
        prx = proc_catalog.like_regex("%" + package.lower() + "%")
        rows += [{"kind": "package", "nspname": s, "pkgname": k, "proname": ""}
                 for s, k in proc_catalog.packages(procs) if prx.match(k.lower())]
    return rows


@projector("procinfo.locate_search", "proctune.locate_search")
def locate_search(st, params):
    rows = _search_rows(st, p_str(params, "name"), p_str(params, "package"))
    rows.sort(key=lambda r: (r["kind"], r["nspname"], r["pkgname"], r["proname"]))
    return rows[:SEARCH_LIMIT]


def _def_row(proc: Proc, compat: str) -> Dict[str, Any]:
    return {"nspname": proc.schema, "proname": proc.name, "lanname": proc.lang, "prosrc": proc_text.prosrc(proc),
            "args": proc_text.function_arguments(proc.args, compat), "package": proc.package}


def _def_order(proc: Proc):
    """ORDER BY (nspname = 'public') DESC, nspname, pkgname —— 独立过程的 pkgname 是 NULL,升序排在最后。"""
    return (proc.schema != "public", proc.schema, proc.package == "", proc.package, proc.oid)


@projector("procinfo.proc_def", "proctune.proc_def")
def proc_def(st, params):
    name, schema, package = p_str(params, "name"), p_str(params, "schema"), p_str(params, "package")
    hits = [p for p in proc_catalog.procs_in(st) if p.name == name and (not schema or p.schema == schema)
            and (not package or p.package == package)]
    compat = _compat(st)
    return [_def_row(p, compat) for p in sorted(hits, key=_def_order)[:PROC_DEF_LIMIT]]


@projector("procinfo.source_adm", "proctune.source_adm")
def source_adm(st, params):
    lines = proc_text.adm_source(proc_catalog.procs_in(st), p_str(params, "name"))
    return [{"owner": o, "name": n, "type": t, "line": i, "text": x} for o, n, t, i, x in lines[:SOURCE_LIMIT]]
