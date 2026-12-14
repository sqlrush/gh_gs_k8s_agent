"""explain 家族:定位会话、取语句、取计划(估算 / 执行历史 / 运行态)、内核能力探测。

- active_pid / session_by_pid:此刻的 pg_stat_activity(st.sessions,与 session / lockwait 家族同源)。
- from_history / from_statement / plan_from_history:见 model/sqlplan_stmt(statement_history 与 dbe_perf.statement)。
- plan_text / plan_text_analyze:EXPLAIN (ANALYZE false …),两条脚本正文相同,都只出估算计划(model/sqlplan_engine)。
- runtime_plan(_int4):gs_get_explain(pid);内核没有这个函数时按真库报函数不存在;线程号超出 int4 时
  ::integer 按真库报 integer out of range;会话空闲 / 不存在 / 还没进入执行给 NULL(待核实)。
  连接池按秒重挑在执行的槽位,长语句在后面几秒可能挑不到:此刻这条连接没在执行时,往回最多找
  RUNTIME_LOOKBACK_S 秒,最近一次在执行的语句按单次耗时算到现在还没跑完就给它的计划(只影响这一处,
  会话列表不变)。
- kernel_funcs:version() 与 pg_proc 里两个函数的参数写法(世界 sqlplan.kernel_funcs)。
- relation_schemas:pg_class 里名字对上的表(本库)。
"""
from __future__ import annotations

from typing import Any, Dict, List

from ..backend import BackendHttpError
from ..model import sqlplan_catalog as cat
from ..model import sqlplan_engine as eng
from ..model import sqlplan_stmt as stm
from ..model.sqlplan_auto import PlanError
from ..model.sqlplan_sqltext import quoted_names
from . import _util as u
from . import projector

_JDBC_ERROR = "SQL execution failed via JDBC on instance {node}: ERROR:  {msg}"
INT4_MAX = 2147483647
RUNTIME_LOOKBACK_S = 30         # gs_get_explain 往回找还在跑的语句的上限(秒)


def db_error(st, msg: str) -> BackendHttpError:
    return BackendHttpError(400, _JDBC_ERROR.format(node=st.inst.node_name, msg=msg))


def explain_rows(st, params, fmt: str) -> List[Dict[str, Any]]:
    try:
        return eng.explain(st, str(params.get("sql") or ""), fmt)
    except PlanError as exc:
        raise db_error(st, str(exc)) from exc


@projector("explain.plan_text", "explain.plan_text_analyze")
def plan_text(st, params):
    return explain_rows(st, params, "text")


def _activity(st, v) -> Dict[str, Any]:
    return {"pid": v.pid, "unique_sql_id": v.sql_id or 0, "query": v.query,
            "query_start": u.local(st, v.query_start), "state": v.state}


@projector("explain.active_pid")
def active_pid(st, params):
    sid = u.p_int(params, "sql_id", 0)
    hits = [v for v in st.sessions if (v.sql_id or 0) == sid and v.state == "active" and v.kind != "self"
            and v.query_start is not None]
    hits.sort(key=lambda v: (v.query_start, v.pid))
    return [{k: val for k, val in _activity(st, v).items() if k != "state"} for v in hits[:1]]


@projector("explain.session_by_pid")
def session_by_pid(st, params):
    v = st.session_by_pid(u.p_int(params, "pid", 0))
    return [_activity(st, v)] if v is not None else []


@projector("explain.kernel_funcs")
def kernel_funcs(st, params):
    rows = [{"item": "version", "detail": st.model.identity.version}]
    funcs = cat.kernel_funcs(st)
    rows.extend({"item": "func:" + name, "detail": funcs[name]} for name in ("gs_get_explain", "gs_get_kernel_info")
                if name in funcs)
    return rows


@projector("explain.relation_schemas")
def relation_schemas(st, params):
    names = quoted_names(str(params.get("names") or ""))
    return [{"nspname": t.schema, "relname": t.name} for t in cat.tables_named(st, names)]


def _still_running(st, view) -> bool:
    """这次执行按单次耗时算,到此刻还没跑完。"""
    sql = st.sql_by_id(view.sql_id)
    return sql is not None and view.query_start + sql.per_call(view.query_start, "ms") / 1000.0 > st.t


def _recent_active(st, pid: int):
    """往回逐秒找这条连接最近一次在执行的视图(最多 RUNTIME_LOOKBACK_S 秒);找不到给 None。"""
    for back in range(1, RUNTIME_LOOKBACK_S + 1):
        past = next((v for v in st.sessions_at(st.t - back) if v.pid == pid), None)
        if past is not None and past.state == "active":
            return past
    return None


def running_view(st, pid: int):
    """gs_get_explain 看到的会话:此刻在执行就是它;连接池的连接此刻没在执行时,最近一次在执行的语句
    还没跑完的话算它(见模块说明);其余照此刻的视图(空闲、不存在等,计划给 NULL)。"""
    view = st.session_by_pid(pid)
    if view is None or view.kind != "pool" or view.state == "active":
        return view
    past = _recent_active(st, pid)
    ok = past is not None and past.sql_id and past.query_start is not None and _still_running(st, past)
    return past if ok else view


def _runtime(st, pid: int, argtype: str):
    if "gs_get_explain" not in cat.kernel_funcs(st):
        raise db_error(st, "function gs_get_explain(%s) does not exist" % argtype)
    return [{"plan": eng.runtime_plan(st, running_view(st, pid))}]


@projector("explain.runtime_plan")
def runtime_plan(st, params):
    return _runtime(st, u.p_int(params, "pid", 0), "bigint")


@projector("explain.runtime_plan_int4")
def runtime_plan_int4(st, params):
    pid = u.p_int(params, "pid", 0)
    if abs(pid) > INT4_MAX:
        raise db_error(st, "integer out of range")
    return _runtime(st, pid, "integer")


@projector("explain.plan_from_history")
def plan_from_history(st, params):
    return stm.plan_from_history(st, u.p_int(params, "sid", 0), 8)


@projector("explain.from_history", "sqlfetch.from_history", "sqlreview.from_history", "sqltune.from_history")
def from_history(st, params):
    return stm.from_history(st, u.p_int(params, "sid", 0))


@projector("explain.from_statement", "sqlfetch.from_statement", "sqlreview.from_statement", "sqltune.from_statement")
def from_statement(st, params):
    return stm.from_statement(st, u.p_int(params, "sid", 0))
