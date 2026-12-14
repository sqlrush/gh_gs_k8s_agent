"""健康检查 · 会话与实例概况:health.overview、conn_states、conn_concentration、thread_pool、long_xact、
db_concurrency、prepared_xacts。

会话一律取 st.sessions(此刻 pg_stat_activity 的全部条目,含 GRMP 自己这一条),所以
overview.numbackends = conn_states 各状态之和 = thread_pool.real_sessions;最老事务与 long_xact 第一行同源(xact_start)。
"""
from __future__ import annotations

from collections import Counter

from ..model import health_cfg as hc
from . import _util as u
from . import projector

_XACT_STATES = ("active", "idle in transaction")
_POOL_ATTR_DEFAULT = "16, 2, (nobind)"     # openGauss 默认值;GaussDB 商用版待核实


def _cache_hit_pct(st) -> float:
    hit = st.db_cum("blks_hit")
    read = st.db_cum("blks_read")
    return 100.0 if hit + read == 0 else round(100.0 * hit / (hit + read), 2)


def _xact_clients(st):
    """state 为 active / 事务内空闲、带 xact_start 的客户端会话(client_port 非空)。"""
    return [v for v in st.sessions if hc.is_client(v) and v.state in _XACT_STATES and v.xact_start is not None]


@projector("health.overview")
def overview(st, params):
    now = hc.now_t(st)
    starts = [v.xact_start for v in _xact_clients(st)]
    oldest = int(round(max(0.0, now - min(starts)))) if starts else 0
    return [{"cache_hit_pct": _cache_hit_pct(st), "numbackends": len(hc.real_sessions(st)),
             "max_conn": int(st.param("max_connections", "1000")), "in_recovery": st.is_standby,
             "oldest_xact_s": oldest}]


@projector("health.conn_states")
def conn_states(st, params):
    counts = Counter(v.state or "<null>" for v in hc.real_sessions(st))
    return [{"state": s, "cnt": n} for s, n in sorted(counts.items(), key=lambda x: (-x[1], x[0]))]


@projector("health.conn_concentration")
def conn_concentration(st, params):
    """活跃的客户端语句按正文分组,取最多的一组(并列时按正文排,结果确定)。"""
    groups = Counter(v.query for v in st.sessions if hc.is_client(v) and v.state == "active" and v.query)
    if not groups:
        return []
    q, c = sorted(groups.items(), key=lambda x: (-x[1], x[0]))[0]
    return [{"q": q, "c": c, "total": sum(groups.values())}]


@projector("health.thread_pool")
def thread_pool(st, params):
    return [{"item": "enable_thread_pool", "value": st.param("enable_thread_pool", "off")},
            {"item": "thread_pool_attr", "value": st.param("thread_pool_attr", _POOL_ATTR_DEFAULT)},
            {"item": "max_connections", "value": st.param("max_connections", "1000")},
            {"item": "real_sessions", "value": len(hc.real_sessions(st))}]


@projector("health.long_xact")
def long_xact(st, params):
    limit = u.p_int(params, "limit", 50)
    now = hc.now_t(st)
    me = st.self_view.pid
    rows = sorted((v for v in _xact_clients(st) if v.pid != me), key=lambda v: (v.xact_start, v.pid))
    return [{"pid": v.pid, "usename": v.user, "state": v.state, "waiting": v.lock_wait is not None,
             "xact_age_s": round(now - v.xact_start, 6), "state_age_s": round(now - v.state_change, 6),
             "query": v.query} for v in rows[:max(0, limit)]]


@projector("health.db_concurrency")
def db_concurrency(st, params):
    """当前库(postgres 类脚本连的是 postgres 库)的 pg_stat_database 一行,核心 st.db_stat 口径。"""
    row = st.db_stat(st.db)
    return [{"deadlocks": hc.counter(row["deadlocks"]), "xact_commit": hc.counter(row["xact_commit"]),
             "xact_rollback": hc.counter(row["xact_rollback"])}]


@projector("health.prepared_xacts")
def prepared_xacts(st, params):
    """pg_prepared_xacts 是实例级视图;备库上回放出来的两阶段事务同样可见(待核实)。"""
    return [{"cnt": sum(1 for p in hc.of(st).prepared if p.alive(st.t))}]
