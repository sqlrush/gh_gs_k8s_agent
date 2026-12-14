"""锁等待(时段回看,只读落表的 gs_asp):lockwait.hist_pairs、lockwait.hist_sessions、lockwait.hist_status。

数据都来自 model/realtime_asp.py:样本时刻 = st.asp_times(起, 止);只采活跃会话(事务内空闲的根会话不进样本,
只能从等待方的 block_sessionid 反推);比采样间隔短的等待天然采不到。
- hist_pairs:按(等待者、阻塞者、事件、模式、locktag、语句)聚合,采到次数、首末次时刻。lock_object 只在锁标签
  解析出**本库**(脚本在 postgres 库执行)的表时给出,业务库的表在这里是空串 —— 与真库一致。
- hist_sessions:时段内出现在阻塞对里的会话(等待者与阻塞者),每个只返回时段内**最后一个**样本,samples 是它在时段内
  被采到的次数(07-REP 的 REP-4 关键证据 5 考这个)。
- hist_status:ASP 参数、时段内落表的行数(= 各样本时刻活跃会话数之和,与 hist_* 看到的样本完全一致)、
  gs_asp 里样本的起止、数据库此刻。
"""
from __future__ import annotations

from typing import Dict, List, Tuple

from ..model import env_params
from ..model import realtime_asp as ra
from ..model import realtime_locks as rl
from ..model import realtime_rows as rr
from ..sqltext import normalize as normalize_sql
from . import _util as u
from . import projector

_ASP_PARAMS = frozenset({"enable_asp", "asp_sample_interval", "asp_flush_rate", "asp_retention_days",
                         "asp_flush_mode", "asp_sample_num"})


def _window(st, params):
    a, b = u.p_time(st, params, "begin_time"), u.p_time(st, params, "end_time")
    return [] if a is None or b is None else st.asp_times(a, b)


def _pair_key(st, r: ra.AspRow) -> Tuple:
    return (r.view.sessionid, r.blocker.sessionid, ra.asp_event(r.view) or "", r.lock.mode,
            rl.locktag(st, r.lock, r.view), r.view.sql_id)


@projector("lockwait.hist_pairs")
def hist_pairs(st, params):
    limit = u.p_int(params, "limit", 50)
    groups: Dict[Tuple, List[ra.AspRow]] = {}
    for r in ra.pair_rows(st, _window(st, params)):
        groups.setdefault(_pair_key(st, r), []).append(r)
    out = []
    for key, rows in groups.items():
        first, last = rows[0], rows[-1]
        out.append({"waiter_sessionid": key[0], "holder_sessionid": key[1], "wait_event": key[2], "waiter_mode": key[3],
                    "locktag": key[4], "lock_decoded": rl.locktag_decode(st, last.lock, last.view),
                    "lock_object": rl.lock_object(st, last.lock), "waiter_sql_id": key[5],
                    "waiter_query": max(normalize_sql(r.view.query)[:300] for r in rows), "samples": len(rows),
                    "first_seen": rr.sec(st, first.t), "last_seen": rr.sec(st, last.t)})
    out.sort(key=lambda r: (-r["samples"], r["waiter_sessionid"], r["holder_sessionid"]))
    return out[:max(0, limit)]


@projector("lockwait.hist_sessions")
def hist_sessions(st, params):
    limit = u.p_int(params, "limit", 50)
    times = _window(st, params)
    involved = {}
    for r in ra.pair_rows(st, times):
        involved[(r.view.key, r.view.pid)] = r.view
        involved[(r.blocker.key, r.blocker.pid)] = r.blocker
    out = []
    for s in ra.SessionScan(st, times).report(involved.values()):
        v = s.view
        out.append({"sessionid": v.sessionid, "state": v.state, "last_event": ra.asp_event(v) or "",
                    "sql_id": v.sql_id, "query": normalize_sql(v.query)[:300], "application_name": v.app,
                    "client_addr": rr.host(v.client_addr), "xact_start": rr.sec(st, v.xact_start) or "",
                    "samples": s.samples})
    out.sort(key=lambda r: r["sessionid"])
    return out[:max(0, limit)]


def _table_range(st) -> Tuple[object, object]:
    """gs_asp 里样本的最早、最新时刻(保留期内,不晚于此刻)。"""
    step = st.retention.asp_interval
    head = st.asp_times(st.t - st.retention.asp_retention, st.t - st.retention.asp_retention + step * 2)
    tail = st.asp_times(st.t - step * 2, st.t)
    return (rr.sec(st, head[0]) if head else "", rr.sec(st, tail[-1]) if tail else "")


@projector("lockwait.hist_status")
def hist_status(st, params):
    # pg_settings 的现值与 env.* / config.* 同源(model/env_params.py);视图按参数名排序
    settings = sorted((r for r in env_params.session_rows(st, st.t, st.db) if r.name in _ASP_PARAMS), key=lambda r: r.name)
    rows = [{"item": r.name, "value": r.setting} for r in settings]
    first, last = _table_range(st)
    rows += [{"item": "samples_in_window", "value": str(ra.asp_total(st, _window(st, params)))},
             {"item": "table_first", "value": first}, {"item": "table_last", "value": last},
             {"item": "now", "value": rr.sec(st, st.self_view.xact_start or st.t)}]      # now() = 本事务开始时刻
    return rows
