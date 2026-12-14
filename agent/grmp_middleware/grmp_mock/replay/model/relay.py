"""接力等锁(世界文件的 relays 一节):两个明确会话按批轮流持有同一行锁。

典型场景:同一个批量过程被拉起了两份,每处理一批提交一次,每行都要更新同一行(取流水号),这一行的锁持有到本批提交。
两份同时跑时按批轮流:持有方跑完这一批并提交;等待方开了新一批、走到取号那条语句就排队,等持有方的事务号;
持有方一提交,等待方拿到锁成为下一批的持有方,刚提交的一方开新一批后转而等它。任一时刻恰好一方在等,方向每批翻一次。

写法(两个会话各自在 sessions 里写一条 CALL 步骤,给出开始与结束;不要写 xact / xid,事务由这里按批给出):
  relays:
    - id: possync
      sessions: [A, B]
      from: D0 09:05:00.028               # 第 0 批的持有方拿到锁的时刻
      until: D0 09:57:45                  # 接力结束(先跑完的一方结束;之后另一方独跑)
      first: B                            # 第 0 批的持有方。from 之前它已开跑、在等另一方提交(引子)
      batch_s: 0.51545                    # 持有方一批:从拿到锁到提交
      pre_s: 0.000948                     # 新一批开始后走到取锁那条语句之前(在 CPU 上)
      solo_s: 0.5164                      # 可选:独跑时一批的时长(只决定事务开始时刻与事务号);不写 = 独跑时不分批
      wait_sql: 3304718826                # 等锁时正在执行的语句(最内层)
      busy_sql: {1573902468: 0.121, 3961247085: 0.094, 1185530294: 0.523}   # 在跑时执行哪条:按权重、按毫秒确定性地抽
      row: {tuple: batch.t_serial_ctl, row: "(2,17)"}                     # 争的那一行:等待方持有它的 tuple 锁
      holds: [{relation: trade.t_position, mode: RowExclusiveLock}]        # 事务里持有的表锁(每批重新拿)
      xid: {at: D0 09:00:00, base: 9881200000, per_s: 1830}              # 一批的事务号 = base + (该批开始 - at) × per_s
      deadlock_timeout_s: 1.0             # 可选,默认 1 秒
      deadlocks:                          # 偶发死锁:持有方这一批要改的某行恰好被等待方刚改过,成环
        - {at: D0 09:17:42, victim: A, stall: 0.74, holder_sql: 1290458817, victim_sql: [3077621904, 3304718826]}

死锁:at 写大约的报错时刻。落在 at 附近、受害方(victim)在等的那一批:持有方在 holder_sql 上反过来等受害方的事务号,
受害方等满 deadlock_timeout_s 后报死锁、回滚本批(只做了 1 行)、重做第一行后照样排队;持有方等了 stall 秒后继续,
这一批因此长 stall 秒,之后各批顺延。受害方报错的那几条语句(victim_sql)各记一条执行历史(只进历史,不进累计)。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import noise
from ..world import WorldDoc, WorldError
from .session_types import CPU, LockReq, lock_req, wait_for_event

SECTION = "relays"
ERROR_TAIL_S = 0.0002              # 报死锁比检测到成环晚一点点(报错、清理)
STMT_LEAD_S = 0.00004              # 外层语句比它里面那条 UPDATE 早开始一点点


@dataclass(frozen=True)
class Deadlock:
    k: int                         # 发生在第几批
    start: float                   # 这一批的开始(未顺延前已算好)
    victim: str
    stall: float
    holder_sql: int
    victim_sql: Tuple[int, ...]
    error_at: float                # 受害方报错的时刻


@dataclass(frozen=True)
class Phase:
    """t 时刻某个会话在接力里的样子。"""
    xact_start: float
    xid: int
    sql_id: int
    lock_on: str                   # 在等谁的事务号(会话 id);空串 = 在跑
    wait_start: Optional[float]
    holds_row: bool                # 是否持有争的那一行的 tuple 锁(等待方)


@dataclass(frozen=True)
class Relay:
    id: str
    sessions: Tuple[str, str]
    t0: float
    until: float
    first: str
    batch_s: float
    pre_s: float
    solo_s: Optional[float]
    wait_sql: int
    busy_sql: Tuple[Tuple[int, float], ...]
    row: Optional[LockReq]
    holds: Tuple[LockReq, ...]
    xid_at: float
    xid_base: int
    xid_per_s: float
    timeout_s: float
    deadlocks: Tuple[Deadlock, ...]

    def other(self, sid: str) -> str:
        return self.sessions[1] if sid == self.sessions[0] else self.sessions[0]

    def holder(self, k: int) -> str:
        fi = self.sessions.index(self.first)
        return self.sessions[(fi + k) % 2]

    # -- 批次时间轴 -------------------------------------------------------------

    def start_of(self, k: int) -> float:
        """第 k 批的开始:t0 + k × batch_s,再加上之前各次死锁的停顿。"""
        return self.t0 + k * self.batch_s + sum(d.stall for d in self.deadlocks if d.k < k)

    def index_at(self, t: float) -> int:
        offs = 0.0
        for d in self.deadlocks:
            if t < d.start:
                break
            if t < d.start + self.batch_s + d.stall:
                return d.k
            offs += d.stall
        return int(math.floor((t - self.t0 - offs) / self.batch_s))

    def deadlock_of(self, k: int) -> Optional[Deadlock]:
        return next((d for d in self.deadlocks if d.k == k), None)

    def xid_of(self, batch_start: float, sid: str) -> int:
        return self.xid_base + int((batch_start - self.xid_at) * self.xid_per_s) + self.sessions.index(sid)

    def busy_pick(self, sid: str, t: float) -> int:
        ids = [s for s, _ in self.busy_sql]
        return ids[noise.choose([w for _, w in self.busy_sql], "relay", self.id, sid, math.floor(t * 1000.0))]

    # -- 某会话此刻的样子 ---------------------------------------------------------

    def phase(self, sid: str, call_start: float, t: float) -> Optional[Phase]:
        """会话 sid(CALL 从 call_start 起在跑)t 时刻的事务与等待;不归接力管(独跑且没写 solo_s)给 None。"""
        if self.t0 <= t < self.until:
            return self._relay_phase(sid, call_start, t)
        if t < self.t0 and sid == self.first:
            return self._lead_in(sid, call_start, t)
        return self._solo(sid, call_start, t)

    def _busy(self, sid: str, xact: float, t: float) -> Phase:
        return Phase(xact, self.xid_of(xact, sid), self.busy_pick(sid, t), "", None, False)

    def _waiting(self, sid: str, xact: float, since: float, on: str, sql_id: int, row: bool) -> Phase:
        return Phase(xact, self.xid_of(xact, sid), sql_id, on, since, row)

    def _lead_in(self, sid: str, call_start: float, t: float) -> Phase:
        """from 之前:first 已开跑,第一批走到取锁那条语句就等另一方(独跑中的那一批)提交。"""
        if t < call_start + self.pre_s:
            return self._busy(sid, call_start, t)
        return self._waiting(sid, call_start, call_start + self.pre_s, self.other(sid), self.wait_sql, True)

    def _solo(self, sid: str, call_start: float, t: float) -> Optional[Phase]:
        if not self.solo_s:
            return None
        anchor = max(call_start, self.until) if t >= self.until else call_start
        xact = anchor + math.floor((t - anchor) / self.solo_s) * self.solo_s
        return self._busy(sid, xact, t)

    def _relay_phase(self, sid: str, call_start: float, t: float) -> Phase:
        k = self.index_at(t)
        start, end = self.start_of(k), self.start_of(k + 1)
        dl = self.deadlock_of(k)
        if sid == self.holder(k):
            xact = self.start_of(k - 1) if k > 0 else call_start
            if dl is not None and dl.error_at - dl.stall <= t < dl.error_at:
                return self._waiting(sid, xact, dl.error_at - dl.stall, self.other(sid), dl.holder_sql, False)
            return self._busy(sid, xact, t)
        return self._waiter_phase(sid, start, end, dl, t)

    def _waiter_phase(self, sid: str, start: float, end: float, dl: Optional[Deadlock], t: float) -> Phase:
        holder = self.other(sid)
        if t < start + self.pre_s:
            return self._busy(sid, start, t)
        if dl is None or t < dl.error_at:
            return self._waiting(sid, start, start + self.pre_s, holder, self.wait_sql, True)
        redo = dl.error_at + ERROR_TAIL_S
        if t < redo + self.pre_s:                       # 报错、回滚本批后从第一行重做
            return self._busy(sid, start, t)
        return self._waiting(sid, start, redo + self.pre_s, holder, self.wait_sql, True)

    # -- 锁 -------------------------------------------------------------------

    def held(self, sid: str, ph: Phase) -> Tuple[LockReq, ...]:
        out = [LockReq(h.locktype, h.mode, relation=h.relation, xid_of=h.xid_of, since=ph.xact_start) for h in self.holds]
        out.append(LockReq("transactionid", "ExclusiveLock", xid_of="explicit:%s" % sid, since=ph.xact_start))
        if ph.holds_row and self.row is not None and ph.wait_start is not None:
            out.append(LockReq(self.row.locktype, "ExclusiveLock", relation=self.row.relation, xid_of=self.row.xid_of,
                               since=ph.wait_start))
        return tuple(out)

    def lock_wait(self, ph: Phase) -> Optional[LockReq]:
        if not ph.lock_on or ph.wait_start is None:
            return None
        return LockReq("transactionid", "ShareLock", xid_of="explicit:%s" % ph.lock_on, since=ph.wait_start)

    def view_fields(self, sid: str, call_start: float, t: float) -> Optional[Dict[str, Any]]:
        """activity.explicit_view 用:要覆盖到会话视图上的字段;不归接力管给 None。"""
        ph = self.phase(sid, call_start, t)
        if ph is None:
            return None
        lw = self.lock_wait(ph)
        return {"xact_start": ph.xact_start, "xid": ph.xid, "sql_id": ph.sql_id, "held": self.held(sid, ph),
                "lock_wait": lw, "wait": wait_for_event("transactionid") if lw is not None else CPU,
                "wait_start": ph.wait_start if lw is not None else None}


# -- 解析 ----------------------------------------------------------------------

def _req_float(spec: Mapping[str, Any], key: str, where: str) -> float:
    try:
        val = float(spec[key])
    except (KeyError, TypeError, ValueError) as exc:
        raise WorldError("%s 缺 %s 或写得不对(要正数):%r" % (where, key, spec.get(key))) from exc
    if val <= 0:
        raise WorldError("%s 的 %s 要是正数:%r" % (where, key, val))
    return val


def _busy(spec: Mapping[str, Any], where: str) -> Tuple[Tuple[int, float], ...]:
    raw = spec.get("busy_sql")
    if not isinstance(raw, Mapping) or not raw:
        raise WorldError("%s 缺 busy_sql(写成 {SQL 编号: 权重})" % where)
    out = tuple((int(k), float(v)) for k, v in raw.items())
    if any(w < 0 for _, w in out) or sum(w for _, w in out) <= 0:
        raise WorldError("%s 的 busy_sql 权重要非负、且不全为 0" % where)
    return out


def _holds(spec: Mapping[str, Any], where: str) -> Tuple[LockReq, ...]:
    out = []
    for item in spec.get("holds") or []:
        req = lock_req(item, "RowExclusiveLock", 0.0)
        if req is None:
            raise WorldError("%s 的 holds 每项写 {relation: 表, mode: 模式}:%r" % (where, item))
        out.append(req)
    return tuple(out)


def _check_sessions(sessions: Sequence[str], explicit_ids: Sequence[str], explicit_raw: Mapping[str, Mapping[str, Any]],
                    where: str) -> Tuple[str, str]:
    if len(sessions) != 2 or sessions[0] == sessions[1]:
        raise WorldError("%s 的 sessions 要写两个不同的明确会话 id:%r" % (where, list(sessions)))
    for sid in sessions:
        if sid not in explicit_ids:
            raise WorldError("%s 引用的明确会话 %s 不存在" % (where, sid))
        raw = explicit_raw.get(sid) or {}
        if raw.get("xact") or raw.get("xid"):
            raise WorldError("%s 的会话 %s 不要写 xact / xid:接力会话的事务由 relays 按批给出" % (where, sid))
    return str(sessions[0]), str(sessions[1])


def _deadlocks(spec: Mapping[str, Any], doc: WorldDoc, rel: Relay, where: str) -> Tuple[Deadlock, ...]:
    out: List[Deadlock] = []
    for n, item in enumerate(sorted(spec.get("deadlocks") or [], key=lambda d: doc.at(d["at"])), 1):
        here = "%s 的第 %d 次死锁" % (where, n)
        victim = str(item.get("victim", ""))
        if victim not in rel.sessions:
            raise WorldError("%s 的 victim 要是 %s 之一:%r" % (here, "/".join(rel.sessions), victim))
        stall = _req_float(item, "stall", here)
        if stall > rel.timeout_s:
            raise WorldError("%s 的 stall(持有方等了多久)不能超过 deadlock_timeout_s" % here)
        part = replace(rel, deadlocks=tuple(out))
        k = part.index_at(doc.at(item["at"]) - rel.timeout_s - rel.pre_s)
        if part.holder(k) == victim:                     # 受害方要是这一批的等待方
            k += 1
        start = part.start_of(k)
        out.append(Deadlock(k=k, start=start, victim=victim, stall=stall, holder_sql=int(item.get("holder_sql", 0)),
                            victim_sql=tuple(int(x) for x in item.get("victim_sql") or [rel.wait_sql]),
                            error_at=start + rel.pre_s + rel.timeout_s))
    return tuple(out)


def _one(spec: Mapping[str, Any], doc: WorldDoc, explicit_ids: Sequence[str],
         explicit_raw: Mapping[str, Mapping[str, Any]]) -> Relay:
    rid = str(spec.get("id", ""))
    where = "relays 的 %s" % (rid or "(没写 id)")
    if not rid:
        raise WorldError("relays 的每项要写 id")
    sessions = _check_sessions(list(spec.get("sessions") or []), explicit_ids, explicit_raw, where)
    first = str(spec.get("first", sessions[0]))
    if first not in sessions:
        raise WorldError("%s 的 first 要是 %s 之一:%r" % (where, "/".join(sessions), first))
    xid = spec.get("xid") or {}
    row = lock_req(spec.get("row"), "ExclusiveLock", 0.0) if spec.get("row") else None
    t0, until = doc.at(spec["from"]), doc.at(spec["until"])
    if until <= t0:
        raise WorldError("%s 的 until 要晚于 from" % where)
    rel = Relay(id=rid, sessions=sessions, t0=t0, until=until, first=first,
                batch_s=_req_float(spec, "batch_s", where), pre_s=float(spec.get("pre_s", 0.0)),
                solo_s=float(spec["solo_s"]) if spec.get("solo_s") else None, wait_sql=int(spec.get("wait_sql", 0)),
                busy_sql=_busy(spec, where), row=row, holds=_holds(spec, where),
                xid_at=doc.at(xid["at"]) if xid.get("at") else t0, xid_base=int(xid.get("base", 9_880_000_000)),
                xid_per_s=float(xid.get("per_s", 1800.0)), timeout_s=float(spec.get("deadlock_timeout_s", 1.0)),
                deadlocks=())
    if rel.pre_s < 0 or rel.pre_s >= rel.batch_s:
        raise WorldError("%s 的 pre_s 要在 0 与 batch_s 之间" % where)
    return replace(rel, deadlocks=_deadlocks(spec, doc, rel, where))


def parse(doc: WorldDoc, explicit_ids: Sequence[str]) -> Tuple[Relay, ...]:
    """世界的 relays 一节;没写给空元组。"""
    raw = doc.section(SECTION) or []
    if not isinstance(raw, list):
        raise WorldError("relays 要写成列表")
    explicit_raw = {str(s.get("id")): s for s in doc.section("sessions") or [] if isinstance(s, Mapping)}
    out = tuple(_one(spec, doc, explicit_ids, explicit_raw) for spec in raw)
    seen: Dict[str, str] = {}
    for rel in out:
        for sid in rel.sessions:
            if sid in seen:
                raise WorldError("明确会话 %s 同时出现在接力 %s 与 %s 里" % (sid, seen[sid], rel.id))
            seen[sid] = rel.id
    return out


def of_session(relays: Sequence[Relay], sid: str) -> Optional[Relay]:
    return next((r for r in relays if sid in r.sessions), None)


# -- 死锁那几次的执行记录(只进执行历史)----------------------------------------------

def deadlock_records(relays: Sequence[Relay], explicit_by_id: Callable[[str], Any], instance: str, a: float, b: float,
                     threshold_ms: float, make: Callable[..., Any], workload, sql_text) -> List[Any]:
    """[a, b) 内报错结束、达到阈值的受害方语句。make 是 history._record;记录的 extra 带 error: deadlock。"""
    out: List[Any] = []
    for rel in relays:
        for dl in rel.deadlocks:
            exp = explicit_by_id(dl.victim)
            if exp is None or exp.instance != instance or not (a <= dl.error_at + ERROR_TAIL_S < b):
                continue
            begin = rel.start_of(dl.k) + rel.pre_s
            holder = rel.other(dl.victim)
            for n, sql_id in enumerate(dl.victim_sql):
                start = begin - STMT_LEAD_S * (len(dl.victim_sql) - 1 - n)
                end = dl.error_at + ERROR_TAIL_S * (1.0 - 0.1 * n)
                if (end - start) * 1000.0 < threshold_ms:
                    continue
                rec = make(workload, sql_id, sql_text(sql_id), exp.app, exp.user, exp.db, exp.pid, exp.client, start,
                           end, "explicit", {"lock": {"xid_of": "explicit:%s" % holder}})
                out.append(_with_error(rec))
    return out


def _with_error(rec: Any) -> Any:
    return replace(rec, extra={**dict(rec.extra or {}), "error": "deadlock detected"})
