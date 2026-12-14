"""锁等待(此刻):lockwait.pairs(成对明细)、lockwait.chain(阻塞边)、lockwait.root_clues(根会话线索)。
时段回看(gs_asp)的三条在 lockwait_hist.py。

口径(回放设计 §5 的 LCK-3 样例):
- pairs 照脚本原样:pg_locks 自连接,等待者和同一把锁(locktag 相同)上**已授予**的持锁者配对,不判冲突。
  所以 LCK-3 里 161 条都指向 A(160 个业务会话 + B);旁观者由技能先滤掉、再按锁队列补回「排在 B 后面」。
- chain 是 pg_thread_wait_status 的 block_sessionid 口径:排在前面的冲突等待者优先,否则冲突的持锁者。
  LCK-3 是两级链:业务会话 → B → A。
- root_clues:会话本身一行 + 同一会话在事务开始前 5 秒以来落进 statement_history 的语句(只有超过 1 秒的慢语句落历史)。
"""
from __future__ import annotations

from ..model import realtime_locks as rl
from ..model import realtime_rows as rr
from ..sqltext import normalize as normalize_sql
from . import _util as u
from . import projector


def _pair(st, w, h):
    wv, hv = w.session, h.session
    return {
        "waiter_pid": wv.pid, "waiter_sessionid": wv.sessionid, "waiter_mode": w.lock.mode,
        "holder_pid": hv.pid, "holder_sessionid": hv.sessionid, "holder_mode": h.lock.mode,
        "locktype": w.lock.locktype, "lock_object": rl.lock_object(st, w.lock), "locktag": rl.locktag(st, w.lock, wv),
        "waiter_wait_s": rr.age_1(st, wv.query_start), "waiter_user": wv.user, "waiter_app": wv.app,
        "waiter_query": wv.query[:300], "holder_state": hv.state, "holder_user": hv.user, "holder_app": hv.app,
        "holder_xact_age_s": rr.age_1(st, hv.xact_start), "holder_query": hv.query[:300]}


@projector("lockwait.pairs")
def pairs(st, params):
    limit = u.p_int(params, "limit", 200)
    graph = st.locks
    out = [_pair(st, w, h) for w in graph.waiting() for h in graph.same_lock_holders(w) if h.pid != w.pid]
    # ORDER BY waiter_wait_s DESC NULLS FIRST:时长未知的排最前;同样时长按等待者、持锁者线程号定序
    out.sort(key=lambda r: (r["waiter_wait_s"] is not None, -(r["waiter_wait_s"] or 0.0), r["waiter_pid"], r["holder_pid"]))
    return out[:limit]


@projector("lockwait.chain")
def chain(st, params):
    rows = [w for w in rl.wait_rows(st) if w.block_sessionid is not None]
    rows.sort(key=lambda w: (w.lock.since if w.lock else 0.0, w.view.pid))
    return [{"sessionid": w.view.sessionid, "block_sessionid": w.block_sessionid} for w in rows]


def _session_row(st, v):
    return {"row_kind": "session", "id_val": v.pid, "app_name": v.app, "client_ip": rr.host(v.client_addr, "local"),
            "state": v.state, "ts_start": rr.sec(st, v.xact_start), "ts_end": rr.sec(st, v.state_change),
            "dur_sec": rr.age_int(st, v.xact_start), "detail": v.query[:200]}


def _hist_row(st, rec):
    slow = rec.duration_ms >= float(st.param("log_min_duration_statement", "1000") or 1000)
    return {"row_kind": "hist_sql", "id_val": rec.sql_id, "app_name": rec.app, "client_ip": rec.client,
            "state": "slow" if slow else "normal", "ts_start": rr.sec(st, rec.start), "ts_end": rr.sec(st, rec.finish),
            "dur_sec": int(round(rec.duration_ms / 1000.0)), "detail": normalize_sql(rec.text)[:200]}


@projector("lockwait.root_clues")
def root_clues(st, params):
    pid, limit = u.p_int(params, "pid", 0), u.p_int(params, "limit", 50)
    v = next((x for x in st.sessions if x.pid == pid), None)
    if v is None:
        return []
    out = [_session_row(st, v)]
    if v.xact_start is not None:
        lo = v.xact_start - 5.0
        recs = [r for r in st.statement_history(lo, st.t) if r.pid == v.sessionid and r.start >= lo]
        recs.sort(key=lambda r: (-int(st.local(r.start).timestamp()), -r.finish))   # ORDER BY ts_start DESC(到秒)
        out.extend(_hist_row(st, r) for r in recs)
    return out[:max(0, limit)]
