"""会话列表样例脚本:session.active_only、session.by_user、session.top_by。全部从 st.sessions(此刻 pg_stat_activity)投影。

行序:前两条脚本没有 ORDER BY,真库按后端状态槽位的顺序返回 —— 后台线程随实例启动最先占槽,之后大体按建连先后;
这里按 backend_start、pid 排,近似槽位顺序(槽位会复用,真库并不严格有序)。
"""
from __future__ import annotations

import datetime as _dt
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..backend import BackendHttpError
from . import _util as u
from . import projector

# 真库语法错误经现场中间件回来的形态(与备库读 unlogged 表同一种 JDBC 报错写法)
_JDBC_ERROR = "SQL execution failed via JDBC on instance {node}: ERROR:  {msg}"


def _slot_order(st) -> List:
    return sorted(st.sessions, key=lambda v: (v.backend_start, v.pid))


def _brief(v) -> Dict[str, Any]:
    return {"pid": v.pid, "usename": v.user, "state": v.state, "application_name": v.app}


def _bool_param(params, key: str) -> bool:
    return u.p_str(params, key).lower() == "true"


@projector("session.active_only")
def active_only(st, params):
    only = _bool_param(params, "active_only")
    limit = u.p_int(params, "limit", 100)
    rows = [_brief(v) for v in _slot_order(st) if not only or v.state == "active"]
    return rows[:max(0, limit)]


@projector("session.by_user")
def by_user(st, params):
    name = u.p_str(params, "username")
    return [_brief(v) for v in _slot_order(st) if v.user == name]


def _sort_key(st, col: str) -> Optional[Callable]:
    """ORDER BY 某列 DESC 的排序键;真库 DESC 默认 NULLS FIRST。认不出的列返回 None。"""
    probe = u.activity_row(st, st.self_view)
    if col not in probe:
        return None

    def key(row: Dict[str, Any]) -> Tuple:
        val = row.get(col)
        if val is None:                      # 空值排在最前(DESC NULLS FIRST)
            return (2, 0)
        if isinstance(val, bool):
            return (1, int(val))
        if isinstance(val, (_dt.datetime, int, float)):
            return (1, val)
        return (1, str(val))
    return key


@projector("session.top_by")
def top_by(st, params):
    col = u.p_str(params, "sort_col").strip('"').lower()
    limit = u.p_int(params, "limit", 100)
    key = _sort_key(st, col)
    if key is None:
        msg = 'column "%s" does not exist' % col
        raise BackendHttpError(400, _JDBC_ERROR.format(node=st.inst.node_name, msg=msg))
    rows = [u.activity_row(st, v) for v in st.sessions]
    rows.sort(key=key, reverse=True)
    return [{"datname": r["datname"], "usename": r["usename"], "state": r["state"],
             "backend_start": r["backend_start"]} for r in rows[:max(0, limit)]]
