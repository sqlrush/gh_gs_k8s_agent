"""事务号与 xmin:pg_running_xacts、gs_txid_oldestxmin()、gs_get_next_xid_csn()、txid_current_snapshot() 共用一套口径,
与 st.sessions 的事务开始时刻一致(LCK-3 的 A 09:20 开事务,就是此刻最老的 xmin)。

  下一个事务号 next_xid(t) = 实例的事务号计数器(counters.xid_per_s 的积分,带 xid_base);备库按回放落后的秒数往前推。
  会话的 xmin:在事务里的会话 = 事务开始那一刻的下一个事务号 − 少量在途(正在提交的短事务);
               不在事务里但在执行的会话按语句开始时刻;空闲会话没有 xmin。
               (openGauss 读已提交下事务内空闲时是否仍保留快照 xmin,按「保留」写,待核实)
  autovacuum worker 的 xmin = 它开始时拿的快照 xmin:当时仍在运行的事务号(含两阶段事务)与「下一个事务号 − 在途」的最小值。
               快照 xmin 只看事务号,不看别的会话的 xmin(只读的长事务没有事务号,不会把 worker 的 xmin 拉老);
               清理用的回收下限(GetOldestXmin)另算,就是下面的最老 xmin。worker 带 vacuum 标志,不计入最老 xmin(PostgreSQL 语义)。
  会话分到的事务号:世界写了 xid 用世界的;增删改语句在执行(没在等表锁)的按语句开始时刻分配;只读事务没有事务号。
  两阶段事务:prepare 那一刻分到事务号,一直占着,直到提交 / 回滚;它没有会话,在 pg_running_xacts 里 xmin 为 0。
  复制槽:replication.slots 里写了 xmin / catalog_xmin 的(health 家族 health_repl.slots_at 的同一批槽,此刻存在的才算)。
  gs_txid_oldestxmin = min(各会话 xmin 与事务号、两阶段事务号、复制槽 xmin、next_xid),不含 vacuum worker。
  快照 xmin(txid_snapshot_xmin)= min(仍在运行的事务号、两阶段事务号、next_xid − 在途)。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional

from .. import noise
from . import health_cfg, health_repl
from .memvac_autovac import is_worker
from .memvac_cfg import of as cfg_of
from .session_types import SessionView

_DML = ("insert", "update", "delete")


@dataclass(frozen=True)
class RunningXact:
    view: SessionView
    xmin: int
    xid: int              # 0 = 没分到事务号
    vacuum: bool


def _lag_seconds(st, t: float) -> float:
    if not st.is_standby:
        return 0.0
    rate = max(1.0, st.im.wal.rate.value(t))
    return st.im.standby_lag(st.inst.node_name, "replay", t) / rate


def next_xid(st, t: Optional[float] = None) -> int:
    tt = st.t if t is None else t
    return int(st.im.xid.value(tt - _lag_seconds(st, tt)))


def in_flight(st, t: float) -> int:
    lo, hi = cfg_of(st).in_flight
    return lo + int((hi - lo) * noise.unit("xid-inflight", st.inst.name, math.floor(t)))


def xmin_at(st, t: float) -> int:
    """t 那一刻拿到的快照 xmin(只看计数器;不含当时更老的长事务)。"""
    return max(3, next_xid(st, t) - in_flight(st, t))


def _xmin_moment(v: SessionView) -> Optional[float]:
    if v.xact_start is not None:
        return v.xact_start
    if v.active and v.query_start is not None:
        return v.query_start
    return None


def assigned_xid(st, v: SessionView) -> int:
    if v.xid is not None:
        return int(v.xid)
    if v.xact_start is None and not v.active:
        return 0
    sql = st.sql_by_id(v.sql_id)
    waiting_rel = v.lock_wait is not None and v.lock_wait.locktype == "relation"
    if sql is None or sql.kind not in _DML or not v.active or waiting_rel or v.query_start is None:
        return 0
    return next_xid(st, v.query_start)


def _plain_xmin(st, v: SessionView) -> Optional[int]:
    at = _xmin_moment(v)
    return None if at is None else xmin_at(st, at)


def _prepared_xids(st, t: float) -> List[int]:
    return [next_xid(st, p.at) for p in health_cfg.of(st).prepared if p.alive(t)]


def running_xacts(st) -> List[RunningXact]:
    """pg_running_xacts 里 xmin 不为 0 的行(含 GRMP 自己这条,由脚本按 pg_backend_pid() 排除)。一次调用内缓存。"""
    cache = st.__dict__.setdefault("_memvac_cache", {})
    if "running" in cache:
        return cache["running"]
    plain, workers = [], []
    for v in st.sessions:
        if is_worker(v):
            workers.append(v)
            continue
        xmin = _plain_xmin(st, v)
        if xmin is not None:
            plain.append(RunningXact(v, xmin, assigned_xid(st, v), False))
    out = list(plain)
    for w in workers:
        older = [r.xid for r in plain if r.xid and r.view.xact_start is not None and r.view.xact_start <= w.backend_start]
        older += _prepared_xids(st, w.backend_start)
        out.append(RunningXact(w, min([xmin_at(st, w.backend_start)] + older), 0, True))
    cache["running"] = out
    return out


def slot_xmins(st) -> List[tuple]:
    """(槽名, xmin 或 None, catalog_xmin 或 None, active):pg_replication_slots 此刻的槽(与 health 家族同一批;
    备库上不列槽,同 health.wal_slots,待核实)。"""
    if st.is_standby:
        return []
    return [(s.spec.name, s.spec.xmin, s.spec.catalog_xmin, s.active)
            for s in health_repl.slots_at(st.im, st.model.doc, st.t)]


def oldest_xmin(st) -> int:
    """gs_txid_oldestxmin():不含 vacuum worker。"""
    vals = [next_xid(st)]
    for r in running_xacts(st):
        if not r.vacuum:
            vals.append(r.xmin)
            if r.xid:
                vals.append(r.xid)
    vals += _prepared_xids(st, st.t)
    for _name, xmin, cxmin, _active in slot_xmins(st):
        vals += [x for x in (xmin, cxmin) if x is not None]
    return min(vals)


def snapshot_xmin(st) -> int:
    """txid_snapshot_xmin(txid_current_snapshot()):最老的仍在运行的事务号。"""
    vals = [xmin_at(st, st.t)]
    vals += [r.xid for r in running_xacts(st) if r.xid]
    vals += _prepared_xids(st, st.t)
    return min(vals)


def snapshot_xmin_at(st, t: float) -> int:
    """历史时刻的快照 xmin(只看计数器与两阶段事务;冻结年龄随时间推算用)。"""
    return min([xmin_at(st, t)] + _prepared_xids(st, t))
