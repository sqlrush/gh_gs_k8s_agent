"""过程定位要用的几样目录事实:库里有哪些 schema、包、过程,LIKE 的匹配规则,模板库。

- schema:系统 schema(openGauss 每个库建库时就有的那一批,名单取自 openGauss 源码的初始化脚本,GaussDB 商用版
  个别待核实)+ 本库表所在的 schema + 本库过程所在的 schema。
- 采集账号是系统管理员(login.account_privs),has_schema_privilege(…, 'USAGE') 对每个 schema 都为真。
- LIKE:% 任意串、_ 任意一个字符、反斜杠转义下一个字符(PostgreSQL 的缺省转义符),整串匹配。
"""
from __future__ import annotations

import re
from typing import Iterable, List, Optional, Tuple

from . import proc_world
from .proc_world import Proc

SYSTEM_SCHEMAS = (
    "pg_catalog", "public", "information_schema", "pg_toast", "cstore", "dbe_perf", "snapshot", "blockchain",
    "db4ai", "dbe_pldebugger", "dbe_pldeveloper", "dbe_sql_util", "dbe_application_info", "dbe_file", "dbe_lob",
    "dbe_match", "dbe_output", "dbe_random", "dbe_raw", "dbe_scheduler", "dbe_session", "dbe_sql", "dbe_task",
    "dbe_utility", "dbe_xml", "dbe_xmldom", "dbe_xmlparser", "pkg_service", "pkg_util", "sqladvisor", "pmk",
    "coverage",
)
TEMPLATE_DBS = ("template0", "template1")


def procs_in(st, db: Optional[str] = None) -> Tuple[Proc, ...]:
    """本库此刻已建好的过程 / 函数(世界 procedures 一节)。"""
    return proc_world.of(st.model).in_db(db or st.db, st.t)


def schemas_in(st, db: Optional[str] = None) -> Tuple[str, ...]:
    name = db or st.db
    business = [t.schema for t in st.model.catalog.tables_in(name)]
    business += [p.schema for p in procs_in(st, name)]
    return tuple(dict.fromkeys(list(SYSTEM_SCHEMAS) + business))


def user_databases(st) -> List[str]:
    """pg_database 里 NOT datistemplate 的库名。"""
    return [d.name for d in st.model.catalog.databases if d.name not in TEMPLATE_DBS]


def like_regex(pattern: str) -> "re.Pattern[str]":
    out, i = [], 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\" and i + 1 < len(pattern):
            out.append(re.escape(pattern[i + 1]))
            i += 2
            continue
        out.append(".*" if ch == "%" else ("." if ch == "_" else re.escape(ch)))
        i += 1
    return re.compile("^" + "".join(out) + "$", re.S)


def like(value: str, pattern: str) -> bool:
    """value LIKE pattern(调用方先各自 lower)。"""
    return bool(like_regex(pattern).match(value))


def is_system_schema(nspname: str) -> bool:
    """locate_search 的排除条件:pg_% / dbe_% 与点名的那几个。"""
    return (like(nspname, "pg_%") or like(nspname, "dbe_%")
            or nspname in ("information_schema", "pkg_service", "pkg_util", "sqladvisor", "db4ai", "snapshot",
                           "blockchain", "cstore", "pmk", "coverage"))


def packages(procs: Iterable[Proc]) -> List[Tuple[str, str]]:
    """(schema, 包名),去重保序。"""
    return list(dict.fromkeys((p.schema, p.package) for p in procs if p.package))
