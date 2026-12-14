"""登录类:login.current_db、login.account_privs。"""
from __future__ import annotations

from . import projector


@projector("login.current_db")
def current_db(st, params):
    db = st.model.catalog.database(st.db)
    return [{"db": st.db, "usr": st.model.identity.grmp_user, "compat": db.compat if db else "A",
             "lctn": None}]


@projector("login.account_privs")
def account_privs(st, params):
    """GRMP 采集账号按管理员权限设定(统一环境:业务连接满了也能连进来查)。"""
    return [{"rolname": st.model.identity.grmp_user, "is_super": 0, "is_sysadmin": 1, "is_monadmin": 1,
             "is_opradmin": 0, "is_auditadmin": 0, "is_replication": 0, "can_dbe_perf": 1, "can_snapshot": 1,
             "member_of": ""}]
