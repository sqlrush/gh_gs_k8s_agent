"""管控 API 投影器:数据库与数据库用户。数据取世界目录(st.model.catalog)、env_params.db_props 与世界里出现过的账号。

  api.gaussdb.db.databases  GET /gaussdb/v3/{project_id}/instances/{id}/databases  GaussDB API 参考 24.7.30.10 §4.16.6
  api.gaussdb.db.users  GET /gaussdb/v3/{project_id}/instances/{id}/db-users  GaussDB API 参考 24.7.30.10 §4.16.7
  api.tpops.db.databases  GET /gaussdb/v3/instances/{instance_id}/databases  TPOPS API 参考 24.7.30.10 §4.4.12
  api.tpops.db.users  GET /gaussdb/v3/instances/{instance_id}/db-users  TPOPS API 参考 24.7.30.10 §4.4.13

口径:
  - 数据库:目录里的库,去掉模板库(template0 / template1 / templatea / templatem),保留 postgres;顺序同目录(库 OID 先后)。
    文档没写列不列系统库,这里的假设:平台列的是能连、能用的库,模板库只用来建库,不列;postgres 是可连接的默认库,照列
    (响应示例里的库都是业务库,与这个假设不冲突)。
    size 照响应示例写成 "N MB"(整数 MB),取 platform_disk.db_bytes(pg_database_size 同一口径,换到此刻);
    character_set = 库编码;collate_set / datctype 取 env_params.db_props(世界 databases 一节的 collate / ctype,默认 C);
    owner 取世界目录的库属主;compatibility_type(仅 GaussDB)照文档取值 GaussDB / M:兼容模式 M、B 写 M,其余写 GaussDB。
  - 用户:世界里出现过的账号去重——初始用户(identity.initial_user)在前,其余按名排序:GRMP 采集账号(identity.grmp_user)、
    SQL 负载与应用连接池的用户、显式会话 / 人群 / 作业 / 后台会话的用户、库属主与表属主。
    属性:初始用户是安装时的系统管理员(各项权限为 true);其余是普通登录账号(可登录、继承权限,其余为 false);
    连接数上限一律 -1(不限);memberof 为 "{}"(世界里没有角色成员关系的事实);lock_status false(世界里没有锁定账号的事实)。
    口令相关的字段(rolpassworddeadline 一类)一律不给。
  - 分页:GaussDB 两个接口的 offset 是页序号(从 0 起;文档:offset=1、limit=10 展示第 11–20 条),TPOPS 两个接口的 offset
    是条数偏移;limit 都是默认 10(1–100)。TPOPS 用户列表的 limit / offset 按字符串传,同样按数字理解。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping

from ...api_platform import param_error
from ..model import env_params
from ..model import platform_disk
from . import _api_util as u

TEMPLATE_DATABASES = ("template0", "template1", "templatea", "templatem")
MB = 1024.0 * 1024.0
SIZE_FORMAT = "%d MB"
COMPAT_M = ("M", "B")
COMPAT_GAUSSDB, COMPAT_M_NAME = "GaussDB", "M"
LIST_DEFAULT_LIMIT = 10
NO_CONN_LIMIT = -1
EMPTY_MEMBEROF = "{}"
ATTRIBUTE_KEYS = ("rolsuper", "rolinherit", "rolcreaterole", "rolcreatedb", "rolcanlogin", "rolreplication",
                  "rolbypassrls")
ADMIN_ATTRIBUTES = dict.fromkeys(ATTRIBUTE_KEYS, True)
LOGIN_ATTRIBUTES = dict(dict.fromkeys(ATTRIBUTE_KEYS, False), rolinherit=True, rolcanlogin=True)


# -- 分页 ------------------------------------------------------------------------------

def _page_index(items: List[Any], typed: Mapping[str, Any]) -> List[Any]:
    """GaussDB:offset 是页序号(从 0 起),换成条数偏移后按统一的分页截取(limit 的校验同 _api_util.page)。"""
    raw = typed.get("offset", 0)
    if isinstance(raw, bool):
        raise param_error("offset")
    try:
        number = int(raw)
    except (TypeError, ValueError):
        raise param_error("offset") from None
    if number < 0:
        raise param_error("offset")
    limit = typed.get("limit", LIST_DEFAULT_LIMIT)
    try:
        start = number * int(limit)
    except (TypeError, ValueError):
        raise param_error("limit") from None
    return u.page(items, {"limit": limit, "offset": max(0, start)}, default_limit=LIST_DEFAULT_LIMIT)


# -- 数据库 ----------------------------------------------------------------------------

def visible_databases(st) -> List[Any]:
    """平台列出的库(去掉模板库,顺序同目录)。"""
    return [d for d in st.model.catalog.databases if d.name not in TEMPLATE_DATABASES]


def _size_text(st, db) -> str:
    return SIZE_FORMAT % int(round(platform_disk.db_bytes(st, db, st.t) / MB))


def _compat(db) -> str:
    return COMPAT_M_NAME if str(db.compat).upper() in COMPAT_M else COMPAT_GAUSSDB


def _database(st, db, gaussdb: bool) -> Dict[str, Any]:
    props = env_params.db_props(st, db.name)
    out: Dict[str, Any] = {"name": db.name, "owner": db.owner, "size": _size_text(st, db),
                           "datctype": props["lc_ctype"], "character_set": db.encoding,
                           "collate_set": props["lc_collate"]}
    if gaussdb:
        out["compatibility_type"] = _compat(db)
    return out


def gaussdb_databases(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    dbs = visible_databases(st)
    return {"databases": [_database(st, d, True) for d in _page_index(dbs, typed)], "total_count": len(dbs)}


def tpops_databases(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    dbs = visible_databases(st)
    shown = u.page(dbs, typed, default_limit=LIST_DEFAULT_LIMIT)
    return {"databases": [_database(st, d, False) for d in shown], "total_count": len(dbs)}


# -- 用户 ------------------------------------------------------------------------------

def _actor_users(model) -> List[str]:
    acts = model.actors
    groups = (acts.explicit, acts.crowds, acts.jobs, acts.background)
    return [x.user for group in groups for x in group]


def known_users(st) -> List[str]:
    """世界里出现过的账号:初始用户在前,其余去重后按名排序。"""
    m = st.model
    ident = m.identity
    names = ([ident.grmp_user] + [s.user for s in m.workload.sqls] + [a.user for a in m.apps] + _actor_users(m)
             + [d.owner for d in m.catalog.databases] + [t.owner for t in m.catalog.tables])
    others = sorted({str(n) for n in names if n} - {ident.initial_user})
    return [ident.initial_user] + others


def _user(st, name: str) -> Dict[str, Any]:
    base = ADMIN_ATTRIBUTES if name == st.model.identity.initial_user else LOGIN_ATTRIBUTES
    return {"name": name, "attribute": dict(base, rolconnlimit=NO_CONN_LIMIT), "memberof": EMPTY_MEMBEROF,
            "lock_status": False}


def gaussdb_users(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    names = known_users(st)
    return {"users": [_user(st, n) for n in _page_index(names, typed)], "total_count": len(names)}


def tpops_users(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    names = known_users(st)
    shown = u.page(names, typed, default_limit=LIST_DEFAULT_LIMIT)
    return {"users": [_user(st, n) for n in shown], "total_count": len(names)}


API_PROJECTORS = {
    "api.gaussdb.db.databases": gaussdb_databases,
    "api.gaussdb.db.users": gaussdb_users,
    "api.tpops.db.databases": tpops_databases,
    "api.tpops.db.users": tpops_users,
}
