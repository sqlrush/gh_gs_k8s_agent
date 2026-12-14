"""资源监控(WLM)与语句内存:gs_wlm_session_statistics / _history、gs_wlm_operator_statistics / _history、
dbe_perf.statement 的排序 / 哈希、statement_history.used_memory。

口径(openGauss 资源监控,参数取 st.param):
  - enable_resource_track=off 时四个 WLM 视图都空。
  - 实时视图:此刻正在执行、估算代价 ≥ resource_track_cost 的语句(与 pg_stat_activity 的同一批会话)。
  - 历史视图(内存里只留约 3 分钟):近 180 秒内结束、代价达标、且执行时间 ≥ resource_track_duration 秒的语句
    (实时视图里的语句结束后转存)。落表(gs_wlm_session_info)要 enable_resource_record=on,不在这里。
  - 算子视图只在 resource_track_level=operator 时有行。
  - queryid 是内核的调试查询号:562949953421312 + 按开始时刻递增的序号(同一次执行在实时 / 历史里一致)。
  - 代价:memvac.wlm.cost 写了用它;否则 = 顺扫表的页数 + 行数 × 0.01 + 每次的物理读 × 4 + 逻辑读 + 行数 × 0.01。
  - 单语句内存峰值(MB):memvac.wlm.peak_mb;否则 = 执行部分内存 + 约 8–12 MB 的执行器固定开销。(待核实)
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .. import noise
from .catalog import PAGE
from .memvac_cfg import of as cfg_of
from .memvac_mem import exec_mb

QID_BASE = 562949953421312
HISTORY_KEEP_S = 180.0
_RE_STR = re.compile(r"'(?:[^']|'')*'")
_RE_NUM = re.compile(r"(?<![\w$.])\d+(?:\.\d+)?(?![\w.])")
_RE_SORT = re.compile(r"\bORDER\s+BY\b", re.I)
_RE_HASH = re.compile(r"\b(GROUP\s+BY|JOIN|DISTINCT)\b", re.I)


@dataclass(frozen=True)
class WlmStmt:
    queryid: int
    sql_id: int
    query: str
    pid: int
    start: float
    finish: Optional[float]
    cost: float
    estimate_mb: int
    peak_mb: int

    def duration_ms(self, now: float) -> int:
        return int(round(((self.finish if self.finish is not None else now) - self.start) * 1000.0))


def _on(st, name: str, default: str) -> bool:
    return str(st.param(name, default) or default).lower() in ("on", "true", "1", "yes")


def track_on(st) -> bool:
    return _on(st, "enable_resource_track", "on")


def operator_level(st) -> bool:
    return str(st.param("resource_track_level", "query") or "query").lower() == "operator"


def _threshold(st) -> float:
    return float(st.param("resource_track_cost", "100000") or 100000)


def _duration_floor_s(st) -> float:
    return float(st.param("resource_track_duration", "60") or 60)


def normalize(text: str) -> str:
    """资源监控记的语句文本:常量换成 ?(参数占位 $n 保留)。"""
    return _RE_NUM.sub("?", _RE_STR.sub("?", text))


def cost_of(st, sql_id: int, t: float) -> float:
    cfg = cfg_of(st)
    if sql_id in cfg.wlm_cost:
        return cfg.wlm_cost[sql_id]
    sql = st.sql_by_id(sql_id)
    if sql is None:
        return 0.0
    cost = 0.0
    for name, spec in sql.tables.items():
        table = st.model.catalog.table(name)
        if table is not None and float(spec.get("seq_scan", 0)) > 0:
            cost += table.heap_bytes(t) / PAGE + 0.01 * table.row_count(t)
        cost += 0.01 * sum(float(spec.get(k, 0)) for k in ("tup_fetched", "tup_returned"))
    pc = sql.per_call
    cost += 4.0 * pc(t, "blks_read") + pc(t, "blks_hit") + 0.01 * (pc(t, "rows") + pc(t, "tup_fetched"))
    return cost


def estimate_mb(st, text: str) -> int:
    ops = len(_RE_SORT.findall(text)) + len(_RE_HASH.findall(text))
    work_mem_mb = int(float(st.param("work_mem", "65536") or 65536) // 1024)
    return ops * work_mem_mb


def queryid(st, pid: int, start: float) -> int:
    return QID_BASE + int(max(0.0, start - st.instance_start) * 1000.0) * 16 + pid % 16


def _peak(st, sql_id: int, mem_mb: float, pid: int, start: float) -> int:
    cfg = cfg_of(st)
    if sql_id in cfg.wlm_peak:
        return int(round(cfg.wlm_peak[sql_id]))
    return int(round(mem_mb + 8.0 + 4.0 * noise.unit("wlm-peak", pid, round(start, 3))))


def running(st) -> List[WlmStmt]:
    """gs_wlm_session_statistics:此刻在执行、代价达标的语句。"""
    if not track_on(st):
        return []
    out = []
    floor = _threshold(st)
    for v in st.sessions:
        if not v.active or v.kind in ("background", "self") or not v.sql_id or v.query_start is None:
            continue
        cost = cost_of(st, v.sql_id, v.query_start)
        if cost < floor:
            continue
        out.append(WlmStmt(queryid(st, v.pid, v.query_start), v.sql_id, normalize(v.query), v.pid, v.query_start, None,
                           cost, estimate_mb(st, v.query), _peak(st, v.sql_id, exec_mb(st, v), v.pid, v.query_start)))
    return out


def _finished_records(st, a: float, b: float):
    seen: Dict[Tuple[int, int, float], object] = {}
    for rec in list(st.statement_history(a, b)) + list(st.executions(a, b)):
        if a <= rec.finish <= b:
            seen.setdefault((rec.sql_id, rec.pid, round(rec.start, 3)), rec)
    return list(seen.values())


def history(st) -> List[WlmStmt]:
    """gs_wlm_session_history:近 3 分钟内结束、代价与执行时间都达标的语句。"""
    if not track_on(st):
        return []
    floor, min_s = _threshold(st), _duration_floor_s(st)
    out = []
    for rec in _finished_records(st, st.t - HISTORY_KEEP_S, st.t):
        if rec.finish - rec.start < min_s:
            continue
        cost = cost_of(st, rec.sql_id, rec.start)
        if cost < floor:
            continue
        mem = float(rec.mem_mb or 0.0)                     # 明确会话的步骤 mem_mb 已由核心折成超出基线的部分
        out.append(WlmStmt(queryid(st, rec.pid, rec.start), rec.sql_id, normalize(rec.text), rec.pid, rec.start,
                           rec.finish, cost, estimate_mb(st, rec.text), _peak(st, rec.sql_id, mem, rec.pid, rec.start)))
    return out


# -- 算子 ------------------------------------------------------------------------------

def _plan_nodes(st, stmt: WlmStmt) -> List[Tuple[str, float]]:
    """(算子名, 占语句内存峰值的比例)。算子名按 openGauss EXPLAIN 的写法,待核实。"""
    sql = st.sql_by_id(stmt.sql_id)
    text = stmt.query.upper()
    nodes: List[Tuple[str, float]] = []
    if sql is not None and sql.kind in ("insert", "update", "delete"):
        nodes.append((sql.kind.capitalize(), 0.3))
    if "LIMIT" in text:
        nodes.append(("Limit", 0.05))
    if _RE_SORT.search(text):
        nodes.append(("Sort", 0.35))
    if re.search(r"\bGROUP\s+BY\b", text):
        nodes.append(("HashAggregate", 0.35))
    elif re.search(r"\b(COUNT|SUM|AVG|MAX|MIN)\s*\(", text):
        nodes.append(("Aggregate", 0.1))
    for name, spec in (sql.tables.items() if sql else ()):
        nodes.append(("Seq Scan" if float(spec.get("seq_scan", 0)) > 0 else "Index Scan", 0.2))
    return nodes or [("Result", 1.0)]


def operators(st, stmt: WlmStmt) -> List[Dict[str, object]]:
    nodes = _plan_nodes(st, stmt)
    total = sum(s for _, s in nodes) or 1.0
    dur = stmt.duration_ms(st.t)
    out = []
    for i, (name, share) in enumerate(nodes, start=1):
        mb = max(1, int(round(stmt.peak_mb * share / total)))
        out.append({"queryid": stmt.queryid, "plan_node_id": i, "plan_node_name": name,
                    "duration": int(dur * (1.0 - 0.08 * (i - 1)) if dur > 0 else 0), "max_peak_memory": mb,
                    "average_peak_memory": mb, "warning": None})
    return out
