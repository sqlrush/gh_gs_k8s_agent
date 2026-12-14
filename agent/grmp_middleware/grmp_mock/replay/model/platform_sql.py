"""平台的 SQL 视图:TopSql、慢 SQL、实时会话。与库内同一批 SQL、同一批会话,只是平台的保留期更长、口径按平台。

  - TopSql:时间窗 [a, b] 内各语句的次数、总耗时、CPU、IO、行数,取语句级累计(model/history_stmt.counters_at,
    与 topsql.top_sql、dbe_perf.statement 同源)在 b 与 a 的差;按各节点分别算再合并(备库上的只读报表也算);
    实例重启前的部分随重启清零(平台按库内视图采集);最大耗时按平均值的确定性倍数给(1.6–3.2 倍)。
  - 慢 SQL:执行历史(State.statement_history,与 diag / slowsql 家族同一批记录)按平台保留期 30 天取,
    再按调用方给的阈值(秒)筛;列表按 (节点, 语句) 汇总,详情逐次给。
  - 实时会话:该节点此刻的客户端会话(pg_stat_activity 同源,不含 GRMP 自己那一条),阻塞会话取锁图的 block 口径。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .. import noise
from . import history_stmt
from .history import StmtRecord
from .platform_nodes import node_state

SLOW_RETENTION_S = 30 * 86400.0
MAX_FACTOR = (1.6, 1.6)
BACKGROUND = "background"


@dataclass(frozen=True)
class TopRow:
    sql_id: int
    query: str
    user: str
    calls: int
    total_ms: float
    cpu_ms: float
    io_ms: float
    rows: float
    blks_read: float
    blks_hit: float
    max_ms: float
    nodes: Tuple[str, ...]


def _counters(ns, t: float) -> Dict[Tuple[int, str], history_stmt.StmtCounter]:
    if t <= ns.instance_start:
        return {}
    return {(c.sql_id, c.user): c for c in history_stmt.counters_at(ns, t)}


def _delta(after: history_stmt.StmtCounter, before: Optional[history_stmt.StmtCounter]) -> Dict[str, float]:
    return {k: float(v) - float(before.values.get(k, 0) if before else 0) for k, v in after.values.items()}


def _node_rows(st, node: str, a: float, b: float) -> List[Tuple[history_stmt.StmtCounter, Dict[str, float]]]:
    ns = node_state(st, node)
    end, start = _counters(ns, b), _counters(ns, max(a, ns.instance_start))
    out = []
    for key, c in end.items():
        d = _delta(c, start.get(key))
        if d.get("calls", 0) >= 1:
            out.append((c, d))
    return out


def top_sql(st, a: float, b: float, nodes: Tuple[str, ...]) -> List[TopRow]:
    """[a, b] 内的 Top SQL(按总耗时从高到低;同耗时按编号)。"""
    acc: Dict[int, Dict[str, object]] = {}
    for node in nodes:
        for c, d in _node_rows(st, node, a, min(b, st.t)):
            item = acc.setdefault(c.sql_id, {"query": c.query, "users": set(), "nodes": set(), "sum": {}})
            item["users"].add(c.user)
            item["nodes"].add(node)
            for k, v in d.items():
                item["sum"][k] = item["sum"].get(k, 0.0) + v
    rows = [_top_row(sid, item) for sid, item in acc.items()]
    return sorted(rows, key=lambda r: (-r.total_ms, r.sql_id))


def _top_row(sid: int, item: Dict[str, object]) -> TopRow:
    s = item["sum"]
    calls = int(round(s.get("calls", 0.0)))
    total = s.get("elapsed_us", 0.0) / 1000.0
    avg = total / calls if calls else 0.0
    users = sorted(item["users"])
    factor = MAX_FACTOR[0] + MAX_FACTOR[1] * noise.unit("plat-topmax", sid)
    return TopRow(sid, str(item["query"]), users[0] if len(users) == 1 else ",".join(users), calls, total,
                  s.get("cpu_us", 0.0) / 1000.0, s.get("io_us", 0.0) / 1000.0, s.get("rows", 0.0),
                  s.get("blks_read", 0.0), s.get("blks_hit", 0.0), avg * factor if calls > 1 else avg,
                  tuple(sorted(item["nodes"])))


# -- 慢 SQL --------------------------------------------------------------------------

def slow_records(st, node: str, a: float, b: float, threshold_s: float) -> List[StmtRecord]:
    """某节点 [a, b] 内结束、耗时不低于阈值的执行(平台保留 30 天)。"""
    ns = node_state(st, node)
    recs = ns.statement_history(a, b, retention_s=SLOW_RETENTION_S)
    return [r for r in recs if r.duration_ms >= threshold_s * 1000.0 and r.sql_id]


@dataclass(frozen=True)
class SlowGroup:
    node: str
    sql_id: int
    text: str
    user: str
    records: Tuple[StmtRecord, ...]

    @property
    def calls(self) -> int:
        return len(self.records)

    def avg(self, key: str) -> float:
        vals = [r.duration_ms if key == "ms" else float(getattr(r, key)) for r in self.records]
        return sum(vals) / len(vals) if vals else 0.0

    @property
    def hit_ratio(self) -> float:
        hit = sum(r.blks_hit for r in self.records)
        read = sum(r.blks_read for r in self.records)
        return hit / (hit + read) if hit + read > 0 else 1.0


def slow_groups(st, nodes: Tuple[str, ...], a: float, b: float, threshold_s: float) -> List[SlowGroup]:
    out = []
    for node in nodes:
        by_sql: Dict[int, List[StmtRecord]] = {}
        for r in slow_records(st, node, a, b, threshold_s):
            by_sql.setdefault(r.sql_id, []).append(r)
        for sid, recs in by_sql.items():
            users = sorted({r.user for r in recs if r.user})
            out.append(SlowGroup(node, sid, recs[0].text, users[0] if users else "", tuple(recs)))
    return sorted(out, key=lambda g: (-g.avg("ms") * g.calls, g.node, g.sql_id))


# -- 实时会话 ------------------------------------------------------------------------

@dataclass(frozen=True)
class LiveSession:
    view: object
    blocker_pid: Optional[int]


def live_sessions(st, node: str) -> List[LiveSession]:
    """该节点此刻的客户端会话(按会话建立先后)。"""
    ns = node_state(st, node)
    views = [v for v in ns.sessions_at(st.t) if v.kind != BACKGROUND]
    graph = st.model.lock_graph(ns.inst.name, st.t)
    blockers: Dict[int, int] = {}
    for row in graph.waiting():
        hit = graph.blocker(row)
        if hit is not None:
            blockers.setdefault(row.session.pid, hit.session.pid)
    views.sort(key=lambda v: (v.backend_start, v.pid))
    return [LiveSession(v, blockers.get(v.pid)) for v in views]
