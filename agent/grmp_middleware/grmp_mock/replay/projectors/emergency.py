"""应急留证:emergency.snapshot_capture。

一次抓 pg_stat_activity 里除采集会话自己以外、非空闲或在等锁的全部会话,关联 pg_thread_wait_status 的等待状态、
请求的锁模式与 block_sessionid。会话、锁、阻塞关系与 lockwait.pairs / lockwait.chain / health.long_xact 同源
(State.sessions + LockGraph),所以同一时刻处处一致:LCK-3 里 161 个等锁会话(160 个业务会话 + B)排最前,
事务内空闲的 A 也在(状态不是 idle)。常驻活跃的后台线程也在,client_connection 为 0、client_ip 为 local。
"""
from __future__ import annotations

from ..model import realtime_locks as rl
from ..model import realtime_rows as rr
from . import _util as u
from . import projector


def _row(st, w):
    v = w.view
    return {"pid": v.pid, "sessionid": v.sessionid, "client_connection": 1 if v.client_port >= 0 else 0,
            "datname": v.db, "usename": v.user, "app_name": v.app, "client_ip": rr.host(v.client_addr, "local"),
            "state": v.state, "wait_status": w.status, "wait_event": w.event, "lockmode": w.lockmode,
            "block_sessionid": w.block_sessionid or 0, "xact_sec": rr.age_int(st, v.xact_start),
            "query_sec": rr.age_int(st, v.query_start), "unique_sql_id": v.sql_id or 0, "query_sample": v.query[:160]}


@projector("emergency.snapshot_capture")
def snapshot_capture(st, params):
    limit = u.p_int(params, "limit", 50)
    picked = [w for w in rl.wait_rows(st)
              if w.view.kind != "self" and (w.view.state != "idle" or w.block_sessionid is not None)]
    rows = [(0 if w.block_sessionid is not None else 1, _row(st, w)) for w in picked]
    rows.sort(key=lambda x: (x[0], -x[1]["xact_sec"], -x[1]["query_sec"], x[1]["pid"]))
    return [r for _k, r in rows[:max(0, limit)]]
