"""白名单通用回答(v1.7.1)· 账号、库、审计:pg_roles、pg_database、pg_query_audit(begin, end)。

- pg_roles:默认账号 = 初始账号(oid 10,超级用户)、GRMP 采集账号(系统管理员 + 监控管理员,与 login.account_privs 一致)、
  各应用连接池 / 人群 / 明确会话 / 作业的账号、库与表的属主,再加几个内置角色;世界 roles 一节按 name 叠上去
  (connlimit、valid_until、各权限标志)。角色 OID 与 health.db_info 的 datdba 同一规则(identity.oid_for)。
- pg_database:catalog 的库;datconnlimit 取世界 databases[].connlimit(默认 -1);非模板库的其余列与 health.db_info 逐字相同。
- pg_query_audit:model/wl_world.audit_records(世界 audit 一节 + 应用换连接的 login_success)。
"""
from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, Iterable, List, Mapping, Optional

from ..identity import oid_for
from . import wl_world

BUILTIN_ROLES = ("gs_role_account_lock", "gs_role_copy_files", "gs_role_directory_create", "gs_role_directory_drop",
                 "gs_role_pldebugger", "gs_role_replication", "gs_role_signal_backend", "gs_role_tablespace")
_ENCODING_ID = {"UTF8": 7, "SQL_ASCII": 0, "GBK": 37}
_TEMPLATES = ("template0", "template1")
PASSWORD_MASK = "********"


def role_oid(st, name: str) -> int:
    """角色 OID:初始账号 10,其余按名字确定(与 health.db_info 的 datdba 同一规则)。"""
    return 10 if name == st.model.identity.initial_user else oid_for("role", name)


def _default_names(st) -> List[str]:
    m = st.model
    names: List[str] = [m.identity.initial_user, m.identity.grmp_user]
    names += [a.user for a in m.apps]
    acts = m.actors
    names += [x.user for x in tuple(acts.crowds) + tuple(acts.explicit) + tuple(acts.jobs) if getattr(x, "user", "")]
    names += [d.owner for d in m.catalog.databases] + [t.owner for t in m.catalog.tables]
    out, seen = [], set()
    for n in names:
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def _default_flags(st, name: str) -> Dict[str, bool]:
    ident = st.model.identity
    if name == ident.initial_user:
        return {k: True for k in wl_world.ROLE_FLAGS}
    flags = {k: False for k in wl_world.ROLE_FLAGS}
    flags["login"] = True
    if name == ident.grmp_user:
        flags.update(sysadmin=True, monadmin=True)
    return flags


def _valid_until(st, raw: Any) -> Optional[_dt.datetime]:
    if raw is None:
        return None
    kind, val = raw
    return val if kind == "abs" else st.local(val)


def _role_row(st, name: str, flags: Mapping[str, bool], spec: Optional[wl_world.RoleSpec]) -> Dict[str, Any]:
    f = dict(flags, **(spec.flags if spec else {}))
    builtin = name in BUILTIN_ROLES
    return {"rolname": name, "rolsuper": f["super"], "rolinherit": True, "rolcreaterole": f["createrole"],
            "rolcreatedb": f["createdb"], "rolcatupdate": f["super"], "rolcanlogin": f["login"],
            "rolreplication": f["replication"], "rolauditadmin": f["auditadmin"], "rolsystemadmin": f["sysadmin"],
            "rolconnlimit": spec.connlimit if spec else -1, "rolpassword": None if builtin else PASSWORD_MASK,
            "rolvalidbegin": None, "rolvaliduntil": _valid_until(st, spec.valid_until) if spec else None,
            "rolrespool": spec.respool if spec else "default_pool", "rolparentid": 0, "roltabspace": None,
            "rolconfig": None, "oid": 1040 + BUILTIN_ROLES.index(name) if builtin else role_oid(st, name),
            "roluseft": f["super"], "rolkind": "n", "nodegroup": None, "roltempspace": None, "rolspillspace": None,
            "rolmonitoradmin": f["monadmin"], "roloperatoradmin": f["opradmin"], "rolpolicyadmin": f["policyadmin"]}


def role_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    """pg_roles:默认账号 + 内置角色 + 世界 roles(同名叠加,新名字追加),按 OID 排。"""
    specs = {r.name: r for r in wl_world.spec_of(st.model.doc).roles}
    rows = [_role_row(st, n, _default_flags(st, n), specs.get(n)) for n in _default_names(st)]
    none = {k: False for k in wl_world.ROLE_FLAGS}
    rows += [_role_row(st, n, none, None) for n in BUILTIN_ROLES]
    known = {r["rolname"] for r in rows}
    rows += [_role_row(st, n, dict(none, login=True), s) for n, s in specs.items() if n not in known]
    return sorted(rows, key=lambda r: (r["oid"], r["rolname"]))


def database_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    """pg_database 全部库(含模板库);非模板库的列与取值同 health.db_info。"""
    limits = wl_world.spec_of(st.model.doc).db_connlimit
    frozen = int(st.im.xid.value(st.t - 2.6 * 86400))
    out = []
    for d in st.model.catalog.databases:
        tmpl = d.name in _TEMPLATES
        owner = 10 if d.owner == st.model.identity.initial_user else oid_for("role", d.owner)
        out.append({"oid": d.oid, "datname": d.name, "datdba": owner, "encoding": _ENCODING_ID.get(d.encoding.upper(), 7),
                    "datcollate": "C", "datctype": "C", "datistemplate": tmpl, "datallowconn": d.name != "template0",
                    "datconnlimit": limits.get(d.name, -1), "datlastsysoid": 12888, "datfrozenxid": 0,
                    "dattablespace": 1663, "datcompatibility": d.compat, "datacl": None, "datfrozenxid64": frozen,
                    "datminmxid": 2, "dattimezone": "PRC", "dattype": "D"})
    return out


def audit_rows(st, ctx) -> List[Dict[str, Any]]:
    """pg_query_audit(begin, end):窗口(ctx.window,场景秒)内本实例的审计记录。"""
    a, b = ctx.window
    port = str(st.param("port", "8000") or "8000")
    out = []
    for r in wl_world.audit_records(st.model, st.inst.name, a, b, st.t):
        out.append({"time": st.local(r.t).replace(microsecond=0), "type": r.type, "result": r.result,
                    "userid": str(role_oid(st, r.username)), "username": r.username, "database": r.database,
                    "client_conninfo": r.client, "object_name": r.object_name, "detail_info": r.detail,
                    "node_name": st.inst.node_name, "thread_id": "%d@%d" % (139900000000000 + r.remote_port * 4096,
                                                                           int(round(r.t)) % 1000000000),
                    "local_port": port, "remote_port": str(r.remote_port)})
    return out


def names_in(rows: Iterable[Mapping[str, Any]], key: str) -> List[str]:
    return [str(r[key]) for r in rows]
