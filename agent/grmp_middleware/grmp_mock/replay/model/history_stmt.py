"""语句级累计(dbe_perf.statement 与 WDR 快照 snap_summary_statement 的口径)。

一条语句按(节点, 执行用户)各一行,值是自实例启动以来的累计(内存态,随重启清零),整数、只增不减:
  - 负载曲线(sqls 的 load):次数、耗时、CPU、数据 IO、返回行数、块读 / 命中、排序 / 哈希落盘按速率积分
    (State.sql_cum 同一口径,带时间扭曲);COMMIT 这类多应用共用的语句按 app 份额拆给各应用的账号。
  - 明确会话与定时作业里**执行完**的语句:与 State.executions / State.sql_cum 同一来源(history.actor_records,
    阈值 0,区间 (起点, t]),每次 +1 次,耗时 / CPU / IO 取执行记录,行数与块数等取 sqls 里同编号条目的单次值
    (history.record_value 的规则;load 分段 rate 写 0 也能给单次值)。没有编号、只有文本的步骤按文本算一个编号(sqltext.unique_sql_id)。
  - 正在执行、还没完成的不计(n_calls 在语句结束时才累加)。
写入行数(插入 / 更新 / 删除)与健康巡检家族同一来源:SQL 自己的 tup_* 字段,没写时按 tables 一节的单次作用乘次数。
排序 / 哈希落盘取单次字段 sort_spill / hash_spill,单位 KB(snap_sort_spill_size 的单位)。
"""
from __future__ import annotations

import functools
import math
from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .. import noise
from . import health_stmt, history
from ..sqltext import unique_sql_id
from .history_text import normalize_query
from .load import Sql

_WL_KEYS = (("calls", "calls", 1.0), ("elapsed_us", "ms", 1000.0), ("cpu_us", "cpu_ms", 1000.0),
            ("io_us", "io_ms", 1000.0), ("rows", "rows", 1.0), ("blks_read", "blks_read", 1.0),
            ("blks_hit", "blks_hit", 1.0), ("sort_kb", "sort_spill", 1.0), ("hash_kb", "hash_spill", 1.0))
VALUE_KEYS = tuple(k for k, _s, _f in _WL_KEYS) + ("ins", "upd", "del")
_OWN_WRITE = (("ins", "tup_inserted"), ("upd", "tup_updated"), ("del", "tup_deleted"))


@dataclass(frozen=True)
class StmtCounter:
    """一条语句、一个执行用户在某一刻的累计值。"""
    sql_id: int
    node: str
    user: str
    query: str                   # 归一后的全文
    values: Mapping[str, int]
    last_updated: Optional[float]

    def get(self, key: str) -> int:
        return int(self.values.get(key, 0))

    @property
    def fetched(self) -> int:    # n_blocks_fetched = 逻辑读(命中 + 物理读)
        return self.get("blks_read") + self.get("blks_hit")

    @property
    def written(self) -> int:
        return self.get("ins") + self.get("upd") + self.get("del")


def _writes(own: Dict[str, float], sql: Optional[Sql], calls: float, t: float) -> Dict[str, float]:
    """写入行数:SQL 自己的 tup_* 字段;没写时按 tables 一节的单次作用 × 次数(health_stmt.write_per_call,同一来源)。"""
    if any(own.values()) or sql is None or calls <= 0:
        return own
    per = health_stmt.write_per_call(sql, t)
    return {k: calls * p for (k, _src), p in zip(_OWN_WRITE, per)}

def _users(model, sql: Sql) -> Dict[str, float]:
    """执行用户 → 份额。共用语句按 app 份额拆;没写账号的退回初始用户。"""
    fallback = sql.user or model.identity.initial_user
    if not sql.shares:
        return {fallback: 1.0}
    users = {a.name: a.user for a in model.apps}
    out: Dict[str, float] = {}
    for app, share in sql.shares.items():
        user = users.get(app) or fallback
        out[user] = out.get(user, 0.0) + share
    return out


def _last_run(sql: Sql, t: float) -> Optional[float]:
    """最近一次执行完的时刻:还在跑就是刚才(确定性的零点几秒前),停了就是最后一段正速率的结束。"""
    seg = sql.segment_at(t)
    if seg is not None and seg.rate > 0:
        return t - min(1.0 / seg.rate, 20.0) * noise.unit("lastupd", sql.id, math.floor(t))
    ends = [min(s.t1, t) for s in sql.segments if s.rate > 0 and s.t0 < t]
    return max(ends) if ends else None


def _workload_part(model, sql: Sql, origin: float, t: float) -> Tuple[Dict[str, float], Dict[str, float]]:
    wl = model.workload
    total = {key: wl.cum(sql, src, origin, t) * f for key, src, f in _WL_KEYS}
    own = {k: wl.cum(sql, src, origin, t) for k, src in _OWN_WRITE}
    total.update(_writes(own, sql, total["calls"], t))
    return total, _users(model, sql)


@functools.lru_cache(maxsize=256)
def exec_records(model, instance: str, origin: float, t: float) -> Tuple[history.StmtRecord, ...]:
    """(origin, t] 内执行完的明确会话步骤与作业运行,与 State.executions 同一写法(语句级 / 表级 / 库级共用)。"""
    return tuple(history.actor_records(model.actors, model.workload, instance, origin, t + 1e-9, 0.0, model.sql_text))


def record_id(rec: history.StmtRecord) -> int:
    return rec.sql_id or unique_sql_id(rec.text)


def record_values(model, rec: history.StmtRecord) -> Dict[str, float]:
    """一次执行对语句累计值的贡献(history.record_value 的规则,换成本模块的键与单位)。"""
    out = {key: history.record_value(rec, src, model.workload) * f for key, src, f in _WL_KEYS}
    own = {k: history.record_value(rec, src, model.workload) for k, src in _OWN_WRITE}
    out.update(_writes(own, model.workload.by_id(rec.sql_id) if rec.sql_id else None, 1.0, rec.start))
    return out


class _Acc:
    """按 (sql_id, 用户) 累加;最后统一取整(向下取整保证只增不减)。"""

    def __init__(self):
        self.vals: Dict[Tuple[int, str], Dict[str, float]] = {}
        self.text: Dict[int, str] = {}
        self.last: Dict[Tuple[int, str], float] = {}

    def add(self, sid: int, user: str, text: str, vals: Mapping[str, float], share: float, last: Optional[float]):
        cur = self.vals.setdefault((sid, user), {k: 0.0 for k in VALUE_KEYS})
        for k in VALUE_KEYS:
            cur[k] += float(vals.get(k, 0.0)) * share
        self.text.setdefault(sid, normalize_query(text))
        if last is not None:
            self.last[(sid, user)] = max(self.last.get((sid, user), last), last)

    def rows(self, node: str) -> List[StmtCounter]:
        out = []
        for (sid, user), vals in self.vals.items():
            ints = {k: int(math.floor(v + 1e-6)) for k, v in vals.items()}
            if ints["calls"] > 0 or ints["elapsed_us"] > 0:
                out.append(StmtCounter(sid, node, user, self.text.get(sid, ""), ints, self.last.get((sid, user))))
        return sorted(out, key=lambda c: (c.sql_id, c.user))


@functools.lru_cache(maxsize=256)
def _counters(model, instance: str, node: str, origin: float, t: float) -> Tuple[StmtCounter, ...]:
    acc = _Acc()
    for sql in model.workload.on(instance):
        if not sql.segments:
            continue
        total, users = _workload_part(model, sql, origin, t)
        last = _last_run(sql, t)
        for user, share in users.items():
            acc.add(sql.id, user, sql.text, total, share, last)
    for rec in exec_records(model, instance, origin, t):
        acc.add(record_id(rec), rec.user or model.identity.initial_user, rec.text, record_values(model, rec), 1.0,
                rec.finish)
    return tuple(acc.rows(node))


def counters_at(st, t: Optional[float] = None) -> Tuple[StmtCounter, ...]:
    """本实例在 t 时刻(默认此刻)的语句级累计,每个 (sql_id, 用户) 一行,只含已执行过的。"""
    tt = st.t if t is None else float(t)
    return _counters(st.model, st.inst.name, st.inst.node_name, float(st.instance_start), tt)


def by_sql(rows: Sequence[StmtCounter]) -> Dict[int, List[StmtCounter]]:
    out: Dict[int, List[StmtCounter]] = {}
    for r in rows:
        out.setdefault(r.sql_id, []).append(r)
    return out


def participants_json(rows: Sequence[StmtCounter]) -> str:
    """json_agg(json_build_array(node, user, calls, elapsed, rows, cpu, io))::text 的写法。"""
    import json
    items = [json.dumps([r.node, r.user, r.get("calls"), r.get("elapsed_us"), r.get("rows"), r.get("cpu_us"),
                         r.get("io_us")], ensure_ascii=False) for r in rows]
    return "[" + ", ".join(items) + "]"
