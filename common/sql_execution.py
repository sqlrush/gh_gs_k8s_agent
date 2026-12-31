"""Unified SQL execution evidence chain (pure Python, stdlib-only, no DB I/O).

Normalizes execution history rows from both ``explain.plan_from_history`` and
``adhoc.stmt_history_window``, parses GaussDB / openGauss text EXPLAIN plans
with attached node-level details (Index Cond, Filter, Hash Cond, Sort Key,
Buffers, Rows Removed, etc.), selects representative executions (preserving
full microsecond precision and never dropping planless peaks), correlates
``gs_asp`` samples with strict sql_id / database / session / timestamp scoping,
and renders compact Markdown comparison tables with explicit missing-data
disclosures.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import re
from typing import Any, Mapping, Optional, Sequence


# ---------------------------------------------------------------------------
# Data structures (frozen dataclasses with .to_dict())
# ---------------------------------------------------------------------------

PLAN_REF_SAME = "same_execution"
PLAN_REF_OTHER = "other_execution"
PLAN_REF_ESTIMATED = "estimated"
PLAN_REF_MISSING = "missing"

ASP_EXACT = "exact_or_supported"
ASP_WINDOW_ONLY = "window_only"
ASP_AMBIGUOUS = "ambiguous"
ASP_UNAVAILABLE = "unavailable"

PEAK_NO_PLAN_GAP = "最慢执行未记录同次执行计划，其他执行的计划仅作对照"
LIMIT_HIT_GAP = "查询命中行数上限(limit_hit)，窗口内可能存在未拉全的执行记录"
CROSS_WINDOW_GAP = "存在跨时间窗边界的执行记录(cross_window)，部分耗时可能落在所选窗口之外"


@dataclass(frozen=True)
class PlanNodeDetail:
    depth: int
    op: str
    rel: str
    index_name: str
    cost_startup: str
    cost_total: str
    est_rows: str
    width: str
    actual_first_ms: str
    actual_last_ms: str
    actual_rows: str
    loops: str
    details: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "depth": self.depth,
            "op": self.op,
            "rel": self.rel,
            "index_name": self.index_name,
            "cost_startup": self.cost_startup,
            "cost_total": self.cost_total,
            "est_rows": self.est_rows,
            "width": self.width,
            "actual_first_ms": self.actual_first_ms,
            "actual_last_ms": self.actual_last_ms,
            "actual_rows": self.actual_rows,
            "loops": self.loops,
            "details": list(self.details),
        }


@dataclass(frozen=True)
class AspMatchSummary:
    match_status: str
    sample_count: int
    total_window_samples: int
    events: tuple[tuple[str, int], ...] = ()
    lockmodes: tuple[str, ...] = ()
    direct_blockers: tuple[str, ...] = ()
    sample_span: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "match_status": self.match_status,
            "sample_count": self.sample_count,
            "total_window_samples": self.total_window_samples,
            "events": [{"event": ev, "count": cnt} for ev, cnt in self.events],
            "lockmodes": list(self.lockmodes),
            "direct_blockers": list(self.direct_blockers),
            "sample_span": self.sample_span,
            "note": self.note,
        }


@dataclass(frozen=True)
class ExecutionRecord:
    execution_key: str
    sql_id: str
    db_name: str
    origin_node: str
    schema_name: str
    session_id: str
    raw_start: str
    raw_finish: str
    source: str
    selection_reasons: tuple[str, ...]
    elapsed_ms: Optional[float]
    db_time_ms: Optional[float]
    cpu_time_ms: Optional[float]
    data_io_time_ms: Optional[float]
    parse_time_ms: Optional[float]
    plan_time_ms: Optional[float]
    execution_time_ms: Optional[float]
    lock_wait_time_ms: Optional[float]
    lwlock_wait_time_ms: Optional[float]
    n_returned_rows: Optional[int]
    n_tuples_returned: Optional[int]
    n_tuples_fetched: Optional[int]
    n_blocks_fetched: Optional[int]
    n_blocks_hit: Optional[int]
    is_slow_sql: Optional[bool]
    query: str
    query_plan: str
    plan_reference: str
    plan_nodes: tuple[PlanNodeDetail, ...]
    asp_match: str = ASP_UNAVAILABLE
    asp_summary: Optional[AspMatchSummary] = None
    gaps: tuple[str, ...] = ()
    cross_window: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "execution_key": self.execution_key,
            "sql_id": self.sql_id,
            "db_name": self.db_name,
            "origin_node": self.origin_node,
            "schema_name": self.schema_name,
            "session_id": self.session_id,
            "raw_start": self.raw_start,
            "raw_finish": self.raw_finish,
            "source": self.source,
            "selection_reasons": list(self.selection_reasons),
            "elapsed_ms": self.elapsed_ms,
            "db_time_ms": self.db_time_ms,
            "cpu_time_ms": self.cpu_time_ms,
            "data_io_time_ms": self.data_io_time_ms,
            "parse_time_ms": self.parse_time_ms,
            "plan_time_ms": self.plan_time_ms,
            "execution_time_ms": self.execution_time_ms,
            "lock_wait_time_ms": self.lock_wait_time_ms,
            "lwlock_wait_time_ms": self.lwlock_wait_time_ms,
            "n_returned_rows": self.n_returned_rows,
            "n_tuples_returned": self.n_tuples_returned,
            "n_tuples_fetched": self.n_tuples_fetched,
            "n_blocks_fetched": self.n_blocks_fetched,
            "n_blocks_hit": self.n_blocks_hit,
            "is_slow_sql": self.is_slow_sql,
            "query": self.query,
            "query_plan": self.query_plan,
            "plan_reference": self.plan_reference,
            "plan_nodes": [n.to_dict() for n in self.plan_nodes],
            "asp_match": self.asp_match,
            "asp_summary": self.asp_summary.to_dict() if self.asp_summary is not None else None,
            "gaps": list(self.gaps),
            "cross_window": self.cross_window,
        }


@dataclass(frozen=True)
class CoverageInfo:
    source: str
    requested_window: str
    effective_window: str
    row_count: int
    limit_hit: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "requested_window": self.requested_window,
            "effective_window": self.effective_window,
            "row_count": self.row_count,
            "limit_hit": self.limit_hit,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SqlExecutionBundle:
    sql_id: str
    db_name: str
    executions: tuple[ExecutionRecord, ...]
    detailed_plan_keys: tuple[str, ...]
    coverage: CoverageInfo
    gaps: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sql_id": self.sql_id,
            "db_name": self.db_name,
            "executions": [e.to_dict() for e in self.executions],
            "detailed_plan_keys": list(self.detailed_plan_keys),
            "coverage": self.coverage.to_dict(),
            "gaps": list(self.gaps),
        }


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

_COST_RE = re.compile(
    r"\(cost=(?P<startup>[\d.]+)\.\.(?P<total>[\d.]+)\s+rows=(?P<rows>\d+)\s+width=(?P<width>\d+)\)"
)
_ACTUAL_RE = re.compile(
    r"\(actual\s+(?:time=(?P<first>[\d.]+)\.\.(?P<last>[\d.]+)\s+)?rows=(?P<rows>\d+)\s+loops=(?P<loops>\d+)\)"
)
_NEVER_EXEC_RE = re.compile(r"\(never executed\)", re.IGNORECASE)
_USING_RE = re.compile(r"\busing\s+((?:\"?[\w$]+\"?\.)?\"?[\w$]+\"?)", re.IGNORECASE)
_REL_RE = re.compile(r"\bon\s+((?:\"?[\w$]+\"?\.)?\"?[\w$]+\"?)", re.IGNORECASE)
_OP_SPLIT_RE = re.compile(r"\s+(?:on|using)\s+", re.IGNORECASE)
_FOOTER_RE = re.compile(
    r"^(?:Datanode Name:|Query Plan\s*$|-{3,}\s*$|\(\d+\s+rows?\)\s*$|"
    r"(?:Total runtime|Execution\s+[Tt]ime|Planning\s+[Tt]ime|Trigger\s+))",
    re.IGNORECASE,
)
_SHORT_TZ_RE = re.compile(r"([+-]\d{2})$")
_COMPACT_TZ_RE = re.compile(r"([+-]\d{2})(\d{2})$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clean_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def strip_datanode_header(plan_text: str) -> str:
    """Remove optional leading ``Datanode Name: ...`` lines from a plan."""
    text = str(plan_text or "").strip("\r\n")
    lines = text.splitlines()
    while lines and lines[0].strip().lower().startswith("datanode name:"):
        lines.pop(0)
    return "\n".join(lines).strip()


def _resolve_relation(head: str, tables: Sequence[str] = ()) -> str:
    m = _REL_RE.search(head)
    if not m:
        return ""
    name = m.group(1).replace('"', "")
    if "." not in name and tables:
        matches = [t for t in tables if str(t).split(".")[-1] == name]
        if len(matches) == 1:
            return str(matches[0])
    return name


def _resolve_index(head: str) -> str:
    m = _USING_RE.search(head)
    return m.group(1).replace('"', "") if m else ""


def parse_plan_nodes(plan_text: str, tables: Sequence[str] = ()) -> tuple[PlanNodeDetail, ...]:
    """Parse text EXPLAIN plan nodes and attach detail lines to their owning node.

    Handles both cost+actual plans, cost-only plans (no fabricated actuals),
    and actual-only synthetic plans. Strips leading ``Datanode Name:`` headers.
    """
    cleaned = strip_datanode_header(plan_text)
    if not cleaned:
        return ()

    raw_nodes: list[dict[str, Any]] = []
    depth_stack: list[tuple[int, int]] = []  # (indent_col, depth)

    for raw_line in cleaned.splitlines():
        if not raw_line.strip():
            continue
        stripped = raw_line.strip()
        if _FOOTER_RE.match(stripped):
            continue

        cost = _COST_RE.search(raw_line)
        actual = _ACTUAL_RE.search(raw_line)
        if cost or actual:
            span_start = cost.start() if cost else actual.start()
            head_raw = raw_line[:span_start]
            arrow_idx = head_raw.find("->")
            if arrow_idx >= 0:
                indent_col = arrow_idx
                head = head_raw[arrow_idx + 2:].strip()
            else:
                indent_col = len(head_raw) - len(head_raw.lstrip(" \t"))
                head = head_raw.strip()

            while depth_stack and depth_stack[-1][0] >= indent_col:
                depth_stack.pop()
            depth = 0 if not depth_stack else depth_stack[-1][1] + 1
            depth_stack.append((indent_col, depth))

            op = _OP_SPLIT_RE.split(head, maxsplit=1)[0].strip()
            rel = _resolve_relation(head, tables)
            index_name = _resolve_index(head)

            details: list[str] = []
            if _NEVER_EXEC_RE.search(raw_line):
                details.append("never executed")

            raw_nodes.append({
                "depth": depth,
                "op": op,
                "rel": rel,
                "index_name": index_name,
                "cost_startup": cost.group("startup") if cost else "",
                "cost_total": cost.group("total") if cost else "",
                "est_rows": cost.group("rows") if cost else "",
                "width": cost.group("width") if cost else "",
                "actual_first_ms": (actual.group("first") or "") if actual else "",
                "actual_last_ms": (actual.group("last") or "") if actual else "",
                "actual_rows": (actual.group("rows") or "") if actual else "",
                "loops": (actual.group("loops") or "") if actual else "",
                "details": details,
            })
        elif raw_nodes:
            # Attach detail lines (Index Cond, Filter, Hash Cond, Group By Key,
            # Sort Key, Sort Method, Buffers, Rows Removed by ..., etc.) to parent node.
            raw_nodes[-1]["details"].append(stripped)

    return tuple(
        PlanNodeDetail(
            depth=n["depth"],
            op=n["op"],
            rel=n["rel"],
            index_name=n["index_name"],
            cost_startup=n["cost_startup"],
            cost_total=n["cost_total"],
            est_rows=n["est_rows"],
            width=n["width"],
            actual_first_ms=n["actual_first_ms"],
            actual_last_ms=n["actual_last_ms"],
            actual_rows=n["actual_rows"],
            loops=n["loops"],
            details=tuple(n["details"]),
        )
        for n in raw_nodes
    )


def _parse_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    if text.startswith("."):
        text = "0" + text
    elif text.startswith("-."):
        text = "-0" + text[1:]
    try:
        return float(text)
    except ValueError:
        return None


def _parse_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value))
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        try:
            return int(round(float(text)))
        except ValueError:
            return None


def _parse_bool(value: Any) -> Optional[bool]:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if not text:
        return None
    if text in ("t", "true", "yes", "y", "1"):
        return True
    if text in ("f", "false", "no", "n", "0"):
        return False
    return None


def _parse_ts(value: Any) -> Optional[datetime]:
    """Parse PostgreSQL / GaussDB timestamp string preserving microseconds."""
    text = _clean_str(value)
    if not text:
        return None
    norm = text.replace("T", " ")
    if norm.endswith(("Z", "z")):
        norm = norm[:-1] + "+00:00"
    elif _SHORT_TZ_RE.search(norm):
        norm = _SHORT_TZ_RE.sub(r"\1:00", norm)
    elif _COMPACT_TZ_RE.search(norm):
        norm = _COMPACT_TZ_RE.sub(r"\1:\2", norm)
    try:
        return datetime.fromisoformat(norm)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(norm[:26], fmt)
        except ValueError:
            continue
    return None


def _align_dt(dt_a: datetime, dt_b: datetime) -> tuple[datetime, datetime]:
    """Align tz-aware and naive datetimes for safe comparison/subtraction."""
    if (dt_a.tzinfo is None) == (dt_b.tzinfo is None):
        return dt_a, dt_b
    return dt_a.replace(tzinfo=None), dt_b.replace(tzinfo=None)


def _us_or_ms(row: Mapping[str, Any], ms_key: str, us_key: str) -> Optional[float]:
    ms_val = _parse_float(row.get(ms_key))
    if ms_val is not None:
        return round(ms_val, 3)
    us_val = _parse_float(row.get(us_key))
    if us_val is not None:
        return round(us_val / 1000.0, 3)
    return None


def make_execution_key(
    db_name: str,
    origin_node: str,
    session_id: str,
    raw_start: str,
    sql_id: str,
) -> str:
    """Deterministic key preserving full microsecond start_time precision."""
    return "|".join((db_name, origin_node, session_id, raw_start, sql_id))


def normalize_history_row(
    row: Mapping[str, Any],
    *,
    sql_id: str = "",
    source: str = "statement_history",
) -> ExecutionRecord:
    """Normalize a row from ``explain.plan_from_history`` or ``adhoc.stmt_history_window``.

    Preserves full microsecond timestamps and strictly separates measured zero
    (``0.0`` / ``0``) from uncollected / missing fields (``None``).
    """
    resolved_sql_id = (
        _clean_str(row.get("unique_query_id"))
        or _clean_str(row.get("sql_id"))
        or _clean_str(sql_id)
    )
    db_name = _clean_str(row.get("db_name") or row.get("database"))
    origin_node = _clean_str(row.get("origin_node"))
    schema_name = _clean_str(row.get("schema_name"))
    session_id = _clean_str(row.get("session_id") or row.get("sessionid"))
    raw_start = _clean_str(row.get("start_time"))
    raw_finish = _clean_str(row.get("finish_time"))

    elapsed_ms = _parse_float(row.get("elapsed_ms"))
    if elapsed_ms is not None:
        elapsed_ms = round(elapsed_ms, 3)
    elif raw_start and raw_finish:
        dt_s, dt_f = _parse_ts(raw_start), _parse_ts(raw_finish)
        if dt_s is not None and dt_f is not None:
            dt_s, dt_f = _align_dt(dt_s, dt_f)
            delta = (dt_f - dt_s).total_seconds() * 1000.0
            if delta >= 0:
                elapsed_ms = round(delta, 3)

    db_time_ms = _us_or_ms(row, "db_time_ms", "db_time")
    cpu_time_ms = _us_or_ms(row, "cpu_time_ms", "cpu_time")
    data_io_time_ms = _us_or_ms(row, "data_io_time_ms", "data_io_time")
    parse_time_ms = _us_or_ms(row, "parse_time_ms", "parse_time")
    plan_time_ms = _us_or_ms(row, "plan_time_ms", "plan_time")
    execution_time_ms = _us_or_ms(row, "execution_time_ms", "execution_time")
    lock_wait_time_ms = _us_or_ms(row, "lock_wait_time_ms", "lock_wait_time")
    lwlock_wait_time_ms = _us_or_ms(row, "lwlock_wait_time_ms", "lwlock_wait_time")

    n_returned_rows = _parse_int(row.get("n_returned_rows"))
    n_tuples_returned = _parse_int(row.get("n_tuples_returned"))
    n_tuples_fetched = _parse_int(row.get("n_tuples_fetched"))
    n_blocks_fetched = _parse_int(row.get("n_blocks_fetched"))
    n_blocks_hit = _parse_int(row.get("n_blocks_hit"))
    is_slow_sql = _parse_bool(row.get("is_slow_sql"))

    query = str(row.get("query") or "").strip()
    query_plan = strip_datanode_header(str(row.get("query_plan") or ""))
    if query_plan:
        plan_reference = PLAN_REF_SAME
        plan_nodes = parse_plan_nodes(query_plan)
    else:
        plan_reference = PLAN_REF_MISSING
        plan_nodes = ()

    gaps: list[str] = []
    if plan_reference == PLAN_REF_MISSING:
        gaps.append("未记录同次执行计划")
    elif plan_nodes and not any(n.actual_last_ms or n.actual_rows for n in plan_nodes):
        gaps.append("计划不含 actual 字段(仅估算代价/行数)")
    if elapsed_ms is None and db_time_ms is None:
        gaps.append("未采集执行耗时(elapsed_ms/db_time_ms)")
    elif elapsed_ms is None:
        gaps.append("未采集墙钟耗时(elapsed_ms)，仅有 db_time_ms")

    breakdown_fields = (
        ("cpu_time_ms", cpu_time_ms),
        ("data_io_time_ms", data_io_time_ms),
        ("lock_wait_time_ms", lock_wait_time_ms),
        ("lwlock_wait_time_ms", lwlock_wait_time_ms),
    )
    missing_breakdown = [name for name, val in breakdown_fields if val is None]
    if len(missing_breakdown) == len(breakdown_fields):
        gaps.append("未采集细分耗时(CPU/IO/锁等待)")
    elif missing_breakdown:
        gaps.append("未采集部分细分耗时(" + "/".join(missing_breakdown) + ")")

    if n_blocks_fetched is None and n_blocks_hit is None:
        gaps.append("未采集块读写统计(n_blocks_fetched/n_blocks_hit)")
    if not session_id:
        gaps.append("未采集 session_id(无法按会话精确关联 ASP)")

    exec_key = make_execution_key(db_name, origin_node, session_id, raw_start, resolved_sql_id)
    return ExecutionRecord(
        execution_key=exec_key,
        sql_id=resolved_sql_id,
        db_name=db_name,
        origin_node=origin_node,
        schema_name=schema_name,
        session_id=session_id,
        raw_start=raw_start,
        raw_finish=raw_finish,
        source=source,
        selection_reasons=(),
        elapsed_ms=elapsed_ms,
        db_time_ms=db_time_ms,
        cpu_time_ms=cpu_time_ms,
        data_io_time_ms=data_io_time_ms,
        parse_time_ms=parse_time_ms,
        plan_time_ms=plan_time_ms,
        execution_time_ms=execution_time_ms,
        lock_wait_time_ms=lock_wait_time_ms,
        lwlock_wait_time_ms=lwlock_wait_time_ms,
        n_returned_rows=n_returned_rows,
        n_tuples_returned=n_tuples_returned,
        n_tuples_fetched=n_tuples_fetched,
        n_blocks_fetched=n_blocks_fetched,
        n_blocks_hit=n_blocks_hit,
        is_slow_sql=is_slow_sql,
        query=query,
        query_plan=query_plan,
        plan_reference=plan_reference,
        plan_nodes=plan_nodes,
        asp_match=ASP_UNAVAILABLE,
        asp_summary=None,
        gaps=tuple(gaps),
        cross_window=False,
    )


# ---------------------------------------------------------------------------
# Selection & coverage logic
# ---------------------------------------------------------------------------

def _record_richness(rec: ExecutionRecord) -> int:
    score = 0
    if rec.plan_reference == PLAN_REF_SAME:
        score += 10
    for val in (
        rec.elapsed_ms, rec.db_time_ms, rec.cpu_time_ms, rec.data_io_time_ms,
        rec.lock_wait_time_ms, rec.lwlock_wait_time_ms, rec.n_returned_rows,
        rec.n_blocks_fetched, rec.n_blocks_hit,
    ):
        if val is not None:
            score += 1
    if rec.raw_finish:
        score += 1
    if rec.session_id:
        score += 1
    return score


def _execution_interval(rec: ExecutionRecord) -> tuple[Optional[datetime], Optional[datetime]]:
    dt_s = _parse_ts(rec.raw_start)
    dt_f = _parse_ts(rec.raw_finish)
    if dt_s is not None and dt_f is not None:
        dt_s, dt_f = _align_dt(dt_s, dt_f)
        return dt_s, dt_f
    if dt_s is not None:
        dur = rec.elapsed_ms if rec.elapsed_ms is not None else rec.db_time_ms
        if dur is not None and dur >= 0:
            return dt_s, dt_s + timedelta(milliseconds=dur)
        return dt_s, dt_s
    return None, None


def _primary_metric(rec: ExecutionRecord, sort_by: str) -> float:
    if sort_by == "db_time":
        val = rec.db_time_ms if rec.db_time_ms is not None else rec.elapsed_ms
    else:
        val = rec.elapsed_ms if rec.elapsed_ms is not None else rec.db_time_ms
    return float(val) if val is not None else -1.0


def _dedupe_tuple(items: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(x for x in items if x))


def select_executions(
    rows: Sequence[Any],
    *,
    sql_id: str = "",
    db_name: str = "",
    requested_keys: Sequence[str] = (),
    window: Optional[tuple[str, str]] = None,
    max_executions: int = 5,
    max_plans: int = 2,
    sort_by: str = "elapsed",
    source: str = "statement_history",
    limit_hit: bool = False,
    requested_window: str = "",
) -> SqlExecutionBundle:
    """Filter, deduplicate, rank, and select representative executions & plans.

    NEVER drops executions without ``query_plan`` prior to ranking.
    Deduplicates by full microsecond key ``(db_name, origin_node, session_id, raw_start, sql_id)``.
    """
    target_sql_id = _clean_str(sql_id)
    target_db = _clean_str(db_name)

    normalized: list[ExecutionRecord] = []
    excluded_other_db = 0
    for idx, item in enumerate(rows):
        rec = item if isinstance(item, ExecutionRecord) else normalize_history_row(
            item, sql_id=target_sql_id, source=source
        )
        if target_sql_id and rec.sql_id and rec.sql_id != target_sql_id:
            continue
        if target_db and rec.db_name and rec.db_name != target_db:
            excluded_other_db += 1
            continue
        # Preserve distinctness if a minimal synthetic row lacks start_time
        if not rec.raw_start and not rec.session_id:
            rec = replace(rec, execution_key=f"{rec.execution_key}#row{idx}")
        normalized.append(rec)

    # Deduplicate by full microsecond execution_key, keeping richer row on collision
    deduped_map: dict[str, ExecutionRecord] = {}
    for rec in normalized:
        key = rec.execution_key
        existing = deduped_map.get(key)
        if existing is None or _record_richness(rec) > _record_richness(existing):
            deduped_map[key] = rec
    candidates = list(deduped_map.values())

    # Apply window overlap & cross_window tagging
    win_start_dt = _parse_ts(window[0]) if window and len(window) == 2 else None
    win_end_dt = _parse_ts(window[1]) if window and len(window) == 2 else None
    if win_start_dt is not None and win_end_dt is not None:
        win_start_dt, win_end_dt = _align_dt(win_start_dt, win_end_dt)
        in_window: list[ExecutionRecord] = []
        for rec in candidates:
            es, ef = _execution_interval(rec)
            if es is None or ef is None:
                in_window.append(rec)
                continue
            es_a, ws_a = _align_dt(es, win_start_dt)
            ef_a, we_a = _align_dt(ef, win_end_dt)
            if ef_a < ws_a or es_a > we_a:
                continue
            is_cross = es_a < ws_a or ef_a > we_a
            if is_cross:
                rec = replace(rec, cross_window=True)
            in_window.append(rec)
        candidates = in_window

    # Effective window & coverage
    starts = [r.raw_start for r in candidates if r.raw_start]
    ends = [r.raw_finish or r.raw_start for r in candidates if (r.raw_finish or r.raw_start)]
    effective_window = f"{min(starts)} ~ {max(ends)}" if starts and ends else ""
    req_win = requested_window or (f"{window[0]} ~ {window[1]}" if window and len(window) == 2 else "")

    cov_reasons: list[str] = []
    if limit_hit:
        cov_reasons.append("达到查询返回上限，窗口内记录可能未完全覆盖")
    if excluded_other_db:
        cov_reasons.append(f"已按目标库 {target_db} 过滤排除 {excluded_other_db} 条其他库记录")
    if not candidates:
        cov_reasons.append("未找到符合条件的执行记录")

    bundle_gaps: list[str] = []
    if limit_hit:
        bundle_gaps.append(LIMIT_HIT_GAP)

    if not candidates or max_executions <= 0:
        resolved_db = target_db
        coverage = CoverageInfo(
            source=source,
            requested_window=req_win,
            effective_window=effective_window,
            row_count=len(candidates),
            limit_hit=bool(limit_hit),
            reason="；".join(cov_reasons),
        )
        if not candidates:
            bundle_gaps.append("指定范围内未查到该 SQL 的执行历史记录")
        return SqlExecutionBundle(
            sql_id=target_sql_id,
            db_name=resolved_db,
            executions=(),
            detailed_plan_keys=(),
            coverage=coverage,
            gaps=_dedupe_tuple(bundle_gaps),
        )

    # Sort descending by primary metric (tie-break by latest raw_start)
    by_primary = sorted(
        candidates,
        key=lambda r: (_primary_metric(r, sort_by), r.raw_start),
        reverse=True,
    )
    by_db_time = sorted(
        [r for r in candidates if r.db_time_ms is not None],
        key=lambda r: (r.db_time_ms, r.raw_start),
        reverse=True,
    )
    by_latest = sorted(candidates, key=lambda r: (r.raw_start, _primary_metric(r, sort_by)), reverse=True)

    selected_order: list[str] = []
    reasons_by_key: dict[str, list[str]] = {}
    rec_by_key = {r.execution_key: r for r in candidates}

    def _pick(rec: Optional[ExecutionRecord], reason: str) -> None:
        if rec is None:
            return
        key = rec.execution_key
        if key in reasons_by_key:
            if reason not in reasons_by_key[key]:
                reasons_by_key[key].append(reason)
            return
        if len(selected_order) >= max_executions:
            return
        selected_order.append(key)
        reasons_by_key[key] = [reason]

    # 1. Requested keys (match either execution_key or raw_start)
    req_set = tuple(_clean_str(k) for k in requested_keys if _clean_str(k))
    for rk in req_set:
        for rec in candidates:
            if rec.execution_key == rk or rec.raw_start == rk:
                _pick(rec, "requested")
                break

    # 2. Primary peak (NEVER drop planless peaks!)
    peak_rec = by_primary[0]
    peak_reason = "peak_db_time" if sort_by == "db_time" else "peak_elapsed"
    _pick(peak_rec, peak_reason)

    # 3. Peak by db_time_ms (if different)
    if by_db_time:
        _pick(by_db_time[0], "peak_db_time")

    # 4. Second peak
    for rec in by_primary:
        if rec.execution_key not in reasons_by_key:
            _pick(rec, "second_peak")
            break

    # 5. Normal / median contrast
    if len(by_primary) >= 3:
        # Ascending by primary metric to find median / fast contrast
        asc = list(reversed(by_primary))
        mid_idx = len(asc) // 2
        contrast_candidates = [asc[mid_idx]] + asc[:mid_idx] + asc[mid_idx + 1:]
        # Prefer unselected record (preferring one with a plan if peak lacks plan)
        unselected = [r for r in contrast_candidates if r.execution_key not in reasons_by_key]
        if unselected:
            if peak_rec.plan_reference != PLAN_REF_SAME:
                with_plan = [r for r in unselected if r.plan_reference == PLAN_REF_SAME]
                _pick(with_plan[0] if with_plan else unselected[0], "median_contrast")
            else:
                _pick(unselected[0], "median_contrast")

    # 6. Latest execution
    _pick(by_latest[0], "latest")

    # 7. Fill remaining slots up to max_executions in descending slowness order
    for rec in by_primary:
        if len(selected_order) >= max_executions:
            break
        if rec.execution_key not in reasons_by_key:
            _pick(rec, "top_slow")

    selected_records = tuple(
        replace(rec_by_key[k], selection_reasons=tuple(reasons_by_key[k]))
        for k in selected_order
    )

    # Select up to max_plans detailed plans: peak (only if same_execution) + contrast
    detailed_keys: list[str] = []
    if max_plans > 0:
        peak_selected = rec_by_key[peak_rec.execution_key]
        if peak_selected.plan_reference == PLAN_REF_SAME and peak_selected.plan_nodes:
            detailed_keys.append(peak_selected.execution_key)
        elif peak_selected.plan_reference != PLAN_REF_SAME:
            bundle_gaps.append(PEAK_NO_PLAN_GAP)

        # Contrast plan: prefer median_contrast, then slowest/other selected with same_execution plan
        if len(detailed_keys) < max_plans:
            contrast_order = sorted(
                selected_records,
                key=lambda r: (
                    0 if "median_contrast" in r.selection_reasons else (
                        1 if "second_peak" in r.selection_reasons else 2
                    ),
                    _primary_metric(r, sort_by),
                ),
            )
            for rec in contrast_order:
                if len(detailed_keys) >= max_plans:
                    break
                if rec.execution_key in detailed_keys:
                    continue
                if rec.plan_reference == PLAN_REF_SAME and rec.plan_nodes:
                    detailed_keys.append(rec.execution_key)

    if any(r.cross_window for r in selected_records):
        bundle_gaps.append(CROSS_WINDOW_GAP)

    # Resolve bundle-level db_name & sql_id
    distinct_dbs = list(dict.fromkeys(r.db_name for r in selected_records if r.db_name))
    resolved_db = target_db or (distinct_dbs[0] if len(distinct_dbs) == 1 else ", ".join(distinct_dbs))
    resolved_sid = target_sql_id or next((r.sql_id for r in selected_records if r.sql_id), "")
    if len(distinct_dbs) > 1 and not target_db:
        cov_reasons.append(f"结果包含多个数据库({', '.join(distinct_dbs)})，未指定单库过滤")

    coverage = CoverageInfo(
        source=source,
        requested_window=req_win,
        effective_window=effective_window,
        row_count=len(candidates),
        limit_hit=bool(limit_hit),
        reason="；".join(cov_reasons),
    )
    return SqlExecutionBundle(
        sql_id=resolved_sid,
        db_name=resolved_db,
        executions=selected_records,
        detailed_plan_keys=tuple(detailed_keys),
        coverage=coverage,
        gaps=_dedupe_tuple(bundle_gaps),
    )


# ---------------------------------------------------------------------------
# ASP correlation
# ---------------------------------------------------------------------------

def _resolve_db_name_from_map(db_oid_map: Optional[Mapping[Any, Any]], raw_dbid: str) -> str:
    if not db_oid_map or not raw_dbid:
        return ""
    if raw_dbid in db_oid_map:
        return _clean_str(db_oid_map[raw_dbid])
    try:
        int_id = int(raw_dbid)
        if int_id in db_oid_map:
            return _clean_str(db_oid_map[int_id])
    except ValueError:
        pass
    # Also support reverse map {db_name: oid}
    for k, v in db_oid_map.items():
        if _clean_str(v) == raw_dbid:
            return _clean_str(k)
    return ""


def _build_asp_summary(
    status: str,
    matched_rows: Sequence[Mapping[str, Any]],
    total_window_samples: int,
    extra_notes: Sequence[str] = (),
) -> AspMatchSummary:
    event_counts: Counter[str] = Counter()
    lockmodes_set: set[str] = set()
    blockers_set: set[str] = set()
    sample_times: list[str] = []

    for row in matched_rows:
        ev = _clean_str(row.get("event")) or _clean_str(row.get("wait_status")) or _clean_str(row.get("state")) or "unknown"
        event_counts[ev] += 1
        lm = _clean_str(row.get("lockmode"))
        if lm and lm.lower() != "none":
            lockmodes_set.add(lm)
        blk = _clean_str(row.get("block_sessionid"))
        if blk and blk not in ("0", "-1") and blk.lower() != "none":
            blockers_set.add(blk)
        st = _clean_str(row.get("sample_time"))
        if st:
            sample_times.append(st)

    events = tuple(sorted(event_counts.items(), key=lambda kv: (-kv[1], kv[0])))
    lockmodes = tuple(sorted(lockmodes_set))
    direct_blockers = tuple(sorted(blockers_set))
    sample_span = f"{min(sample_times)} ~ {max(sample_times)}" if sample_times else ""

    notes: list[str] = []
    if matched_rows:
        notes.append(f"ASP 采样计数({len(matched_rows)}次)不等于精确等待毫秒数，耗时须以 statement_history 实测字段为准")
    if direct_blockers:
        notes.append(
            f"direct_blockers({','.join(direct_blockers)})仅为直接阻塞会话(block_sessionid)，"
            "未经上游锁链追溯不可等同于最终根因会话"
        )
    notes.extend(n for n in extra_notes if n)

    return AspMatchSummary(
        match_status=status,
        sample_count=len(matched_rows),
        total_window_samples=total_window_samples,
        events=events,
        lockmodes=lockmodes,
        direct_blockers=direct_blockers,
        sample_span=sample_span,
        note="；".join(dict.fromkeys(notes)),
    )


def match_asp_samples(
    execution: ExecutionRecord,
    asp_rows: Optional[Sequence[Mapping[str, Any]]],
    *,
    db_oid_map: Optional[Mapping[Any, Any]] = None,
    coverage_note: str = "",
) -> tuple[str, AspMatchSummary, tuple[str, ...]]:
    """Correlate ``gs_asp`` rows to a single ``ExecutionRecord``.

    Rules:
    - Strict ``unique_query_id`` matching: another SQL's rows NEVER match.
    - Respects ``db_name`` (via row ``db_name`` or ``databaseid`` + ``db_oid_map``)
      and ``origin_node`` when available.
    - Returns ``exact_or_supported`` when session + query_start_time (or unique
      unambiguous session + interval) align; ``ambiguous`` when multiple sessions /
      DBs / nodes conflict without disambiguating keys; ``window_only`` when only
      time window overlaps without session key; ``unavailable`` when empty /
      unflushed / unmatched (NEVER claiming "zero wait").
    """
    if not asp_rows:
        gap = coverage_note or "ASP 采样不可用或窗口内无落表样本（不可推断为无等待）"
        summary = AspMatchSummary(
            match_status=ASP_UNAVAILABLE,
            sample_count=0,
            total_window_samples=0,
            note=gap,
        )
        return ASP_UNAVAILABLE, summary, (gap,)

    total_samples = len(asp_rows)
    exec_start, exec_finish = _execution_interval(execution)

    candidates: list[tuple[Mapping[str, Any], bool]] = []  # (row, qst_exact_match)
    unmapped_dbids: set[str] = set()

    for row in asp_rows:
        # 1. Strict unique_query_id check
        row_sid = _clean_str(row.get("unique_query_id") or row.get("sql_id"))
        if execution.sql_id:
            if not row_sid or row_sid != execution.sql_id:
                continue

        # 2. Database check
        row_db = _clean_str(row.get("db_name") or row.get("database"))
        row_dbid = _clean_str(row.get("databaseid"))
        if not row_db and row_dbid:
            row_db = _resolve_db_name_from_map(db_oid_map, row_dbid)
        if execution.db_name:
            if row_db and row_db != execution.db_name:
                continue
            if not row_db and row_dbid:
                unmapped_dbids.add(row_dbid)

        # 3. Origin node check
        row_node = _clean_str(row.get("origin_node"))
        if execution.origin_node and row_node and row_node != execution.origin_node:
            continue

        # 4. Time match (query_start_time exact OR sample_time within execution interval)
        row_qst = _parse_ts(row.get("query_start_time") or row.get("start_time"))
        row_sample = _parse_ts(row.get("sample_time"))

        qst_exact = False
        qst_mismatch = False
        if exec_start is not None and row_qst is not None:
            es_a, qst_a = _align_dt(exec_start, row_qst)
            diff = abs((qst_a - es_a).total_seconds())
            if diff <= 0.005:
                qst_exact = True
            else:
                qst_mismatch = True

        in_interval = False
        if exec_start is not None and exec_finish is not None and row_sample is not None:
            es_a, sm_a = _align_dt(exec_start, row_sample)
            ef_a, sm_b = _align_dt(exec_finish, row_sample)
            # Small 1ms rounding tolerance on interval boundaries
            if (es_a - timedelta(milliseconds=1)) <= sm_a and sm_b <= (ef_a + timedelta(milliseconds=1)):
                in_interval = True

        if qst_mismatch and not qst_exact:
            # Explicit different query_start_time belongs to a different execution
            continue
        if exec_start is not None and not (qst_exact or in_interval):
            continue

        candidates.append((row, qst_exact))

    if not candidates:
        gap = coverage_note or "窗口内未命中该执行对应的 ASP 样本（可能短于采样周期或尚未落表，不可推断为无等待）"
        summary = AspMatchSummary(
            match_status=ASP_UNAVAILABLE,
            sample_count=0,
            total_window_samples=total_samples,
            note=gap,
        )
        return ASP_UNAVAILABLE, summary, (gap,)

    gaps: list[str] = []
    if coverage_note:
        gaps.append(coverage_note)

    # Check session disambiguation
    if execution.session_id:
        sess_exact = [
            (r, qst) for r, qst in candidates
            if _clean_str(r.get("sessionid") or r.get("session_id")) == execution.session_id
        ]
        if sess_exact:
            matched_rows = [r for r, _ in sess_exact]
            distinct_dbids = {
                _clean_str(r.get("databaseid"))
                for r in matched_rows
                if _clean_str(r.get("databaseid")) and not _resolve_db_name_from_map(db_oid_map, _clean_str(r.get("databaseid")))
            }
            distinct_nodes = {_clean_str(r.get("origin_node")) for r in matched_rows if _clean_str(r.get("origin_node"))}
            if len(distinct_dbids) > 1 or (not execution.origin_node and len(distinct_nodes) > 1):
                note = "同一会话匹配到多个未消歧的数据库/节点样本，降级为 ambiguous"
                gaps.append(note)
                summary = _build_asp_summary(ASP_AMBIGUOUS, matched_rows, total_samples, (note, coverage_note))
                return ASP_AMBIGUOUS, summary, _dedupe_tuple(gaps)

            summary = _build_asp_summary(ASP_EXACT, matched_rows, total_samples, (coverage_note,))
            return ASP_EXACT, summary, _dedupe_tuple(gaps)

        # No row matched execution.session_id: check whether candidates have OTHER sessions or empty sessionid
        other_sessions = {
            _clean_str(r.get("sessionid") or r.get("session_id"))
            for r, _ in candidates
            if _clean_str(r.get("sessionid") or r.get("session_id"))
        }
        if other_sessions:
            gap = coverage_note or "窗口内仅见其他会话的同 SQL ASP 样本，未命中当前执行会话（不可推断为无等待）"
            gaps.append(gap)
            summary = AspMatchSummary(
                match_status=ASP_UNAVAILABLE,
                sample_count=0,
                total_window_samples=total_samples,
                note=gap,
            )
            return ASP_UNAVAILABLE, summary, _dedupe_tuple(gaps)

        matched_rows = [r for r, _ in candidates]
        note = "ASP 样本缺少 sessionid，仅按时间窗口重叠关联(window_only)"
        gaps.append(note)
        summary = _build_asp_summary(ASP_WINDOW_ONLY, matched_rows, total_samples, (note, coverage_note))
        return ASP_WINDOW_ONLY, summary, _dedupe_tuple(gaps)

    # execution.session_id is missing: check for multi-session / multi-db / multi-node ambiguity
    matched_rows = [r for r, _ in candidates]
    distinct_sessions = {
        _clean_str(r.get("sessionid") or r.get("session_id"))
        for r in matched_rows
        if _clean_str(r.get("sessionid") or r.get("session_id"))
    }
    distinct_dbids = {
        _clean_str(r.get("databaseid"))
        for r in matched_rows
        if _clean_str(r.get("databaseid")) and not _resolve_db_name_from_map(db_oid_map, _clean_str(r.get("databaseid")))
    }
    distinct_nodes = {_clean_str(r.get("origin_node")) for r in matched_rows if _clean_str(r.get("origin_node"))}

    if len(distinct_sessions) > 1 or len(distinct_dbids) > 1 or (not execution.origin_node and len(distinct_nodes) > 1):
        note = (
            f"同窗口存在并发多会话/多库/多节点样本(sessions={len(distinct_sessions)}, "
            f"unmapped_dbs={len(distinct_dbids)})且缺少 session_id 消歧，降级为 ambiguous"
        )
        gaps.append(note)
        summary = _build_asp_summary(ASP_AMBIGUOUS, matched_rows, total_samples, (note, coverage_note))
        return ASP_AMBIGUOUS, summary, _dedupe_tuple(gaps)

    if all(qst for _, qst in candidates) and len(distinct_sessions) <= 1 and len(distinct_dbids) <= 1:
        summary = _build_asp_summary(ASP_EXACT, matched_rows, total_samples, (coverage_note,))
        return ASP_EXACT, summary, _dedupe_tuple(gaps)

    note = "执行记录缺少 session_id，ASP 仅按时间窗口重叠关联(window_only)"
    gaps.append(note)
    summary = _build_asp_summary(ASP_WINDOW_ONLY, matched_rows, total_samples, (note, coverage_note))
    return ASP_WINDOW_ONLY, summary, _dedupe_tuple(gaps)


# ---------------------------------------------------------------------------
# Markdown escaping & rendering
# ---------------------------------------------------------------------------

_PLAN_REF_LABELS = {
    PLAN_REF_SAME: "同次执行计划",
    PLAN_REF_OTHER: "他次计划对照",
    PLAN_REF_ESTIMATED: "估算计划",
    PLAN_REF_MISSING: "未记录",
}

_REASON_LABELS = {
    "requested": "指定",
    "peak_elapsed": "耗时峰值",
    "peak_db_time": "DBTime峰值",
    "second_peak": "次慢峰值",
    "median_contrast": "常态对照",
    "latest": "最近一次",
    "top_slow": "慢执行",
}


def escape_md_cell(value: Any, *, max_len: int = 0) -> str:
    """Safely escape arbitrary text for a single-line Markdown table cell.

    Neutralizes pipes, newlines, tabs, fenced code delimiters, and control chars
    so untrusted SQL / plan strings cannot break tables or inject Markdown blocks.
    """
    if value is None:
        return ""
    text = str(value)
    text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    text = _CONTROL_CHARS_RE.sub("", text)
    text = text.replace("```", "\\`\\`\\`")
    text = text.replace("|", "\\|")
    text = re.sub(r" {2,}", " ", text).strip()
    if max_len > 0 and len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _fmt_float(val: Optional[float], missing: str = "未采集") -> str:
    if val is None:
        return missing
    if val == 0:
        return "0"
    text = f"{val:.3f}".rstrip("0").rstrip(".")
    return text or "0"


def _fmt_int(val: Optional[int], missing: str = "未采集") -> str:
    if val is None:
        return missing
    return str(val)


def _fmt_breakdown(rec: ExecutionRecord) -> str:
    vals = (rec.cpu_time_ms, rec.data_io_time_ms, rec.lock_wait_time_ms)
    if all(v is None for v in vals):
        return "未采集"
    return " / ".join(_fmt_float(v) for v in vals)


def _fmt_rows(rec: ExecutionRecord) -> str:
    vals = (rec.n_returned_rows, rec.n_tuples_returned, rec.n_tuples_fetched)
    if all(v is None for v in vals):
        return "未采集"
    return " / ".join(_fmt_int(v) for v in vals)


def _fmt_blocks(rec: ExecutionRecord) -> str:
    if rec.n_blocks_fetched is None and rec.n_blocks_hit is None:
        return "未采集"
    return f"{_fmt_int(rec.n_blocks_fetched)} / {_fmt_int(rec.n_blocks_hit)}"


def _fmt_asp(rec: ExecutionRecord) -> str:
    if rec.asp_match == ASP_UNAVAILABLE or rec.asp_summary is None:
        return "未采集/不可用"
    s = rec.asp_summary
    prefix = {
        ASP_EXACT: "精确关联",
        ASP_WINDOW_ONLY: "窗口重叠",
        ASP_AMBIGUOUS: "多会话歧义",
    }.get(rec.asp_match, rec.asp_match)
    parts = [f"{prefix}({s.sample_count}次采样)"]
    if s.events:
        parts.append(s.events[0][0])
    if s.direct_blockers:
        parts.append(f"直接阻塞:{','.join(s.direct_blockers)}")
    return " ".join(parts)


def _fmt_reasons(rec: ExecutionRecord) -> str:
    labels = [_REASON_LABELS.get(r, r) for r in rec.selection_reasons]
    if rec.cross_window:
        labels.append("跨窗")
    return "、".join(labels) if labels else "—"


def render_execution_table(executions: Sequence[ExecutionRecord]) -> str:
    """Render a compact Markdown comparison table for selected executions."""
    if not executions:
        return "（无执行记录）"
    headers = (
        "#", "开始时间(微秒)", "库", "耗时(ms)", "DB Time(ms)",
        "CPU/IO/锁等待(ms)", "返回/顺扫/随扫行", "块读/命中",
        "计划状态", "ASP 关联", "选入理由",
    )
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]
    for idx, rec in enumerate(executions, 1):
        cells = (
            str(idx),
            escape_md_cell(rec.raw_start or "未记录"),
            escape_md_cell(rec.db_name or "未记录"),
            escape_md_cell(_fmt_float(rec.elapsed_ms)),
            escape_md_cell(_fmt_float(rec.db_time_ms)),
            escape_md_cell(_fmt_breakdown(rec)),
            escape_md_cell(_fmt_rows(rec)),
            escape_md_cell(_fmt_blocks(rec)),
            escape_md_cell(_PLAN_REF_LABELS.get(rec.plan_reference, rec.plan_reference)),
            escape_md_cell(_fmt_asp(rec)),
            escape_md_cell(_fmt_reasons(rec)),
        )
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def render_plan_nodes_table(nodes: Sequence[PlanNodeDetail], *, heading: str = "") -> str:
    """Render a compact Markdown operator breakdown table preserving predicates & actuals."""
    out: list[str] = []
    if heading:
        out.append(heading)
        out.append("")
    if not nodes:
        out.append("（未解析出计划算子节点）")
        return "\n".join(out)

    headers = (
        "层级", "算子", "对象/索引", "估算代价", "估算行",
        "实际首..末耗时(ms)", "实际行", "loops", "关键条件与明细",
    )
    out.append("| " + " | ".join(headers) + " |")
    out.append("| " + " | ".join(["---"] * len(headers)) + " |")
    for n in nodes:
        target_parts = [p for p in (n.rel, f"idx:{n.index_name}" if n.index_name else "") if p]
        target = " / ".join(target_parts) if target_parts else "—"
        cost_str = f"{n.cost_startup}..{n.cost_total}" if (n.cost_startup or n.cost_total) else "未记录"
        est_rows_str = n.est_rows or "未记录"
        if n.actual_first_ms or n.actual_last_ms:
            act_time = f"{n.actual_first_ms}..{n.actual_last_ms}"
        else:
            act_time = "未记录(估算)"
        act_rows = n.actual_rows or "未记录(估算)"
        loops = n.loops or "未记录(估算)"
        details = "; ".join(n.details) if n.details else "—"
        op_label = ("-> " if n.depth > 0 else "") + n.op
        cells = (
            f"L{n.depth}",
            escape_md_cell(op_label),
            escape_md_cell(target),
            escape_md_cell(cost_str),
            escape_md_cell(est_rows_str),
            escape_md_cell(act_time),
            escape_md_cell(act_rows),
            escape_md_cell(loops),
            escape_md_cell(details),
        )
        out.append("| " + " | ".join(cells) + " |")
    return "\n".join(out)


def render_bundle_markdown(bundle: SqlExecutionBundle) -> str:
    """Render full execution comparison, up to 2 plan operator tables, and coverage/gap notes."""
    parts: list[str] = ["## 逐次执行对照表", ""]

    cov = bundle.coverage
    cov_bits = [f"来源 `{escape_md_cell(cov.source)}`"]
    if bundle.db_name:
        cov_bits.append(f"目标库 `{escape_md_cell(bundle.db_name)}`")
    cov_bits.append(f"命中记录 {cov.row_count} 条（展示 {len(bundle.executions)} 条）")
    if cov.effective_window:
        cov_bits.append(f"实际时间范围 `{escape_md_cell(cov.effective_window)}`")
    if cov.requested_window:
        cov_bits.append(f"请求窗口 `{escape_md_cell(cov.requested_window)}`")
    if cov.limit_hit:
        cov_bits.append("**已命中行数上限(limit_hit)**")
    parts.append("> " + "；".join(cov_bits) + "。")
    if cov.reason:
        parts.append(f"> 口径说明：{escape_md_cell(cov.reason)}")
    parts.append("")
    parts.append(render_execution_table(bundle.executions))

    rec_by_key = {r.execution_key: r for r in bundle.executions}
    if bundle.detailed_plan_keys:
        parts.append("")
        parts.append("## 关键算子对照表")
        for idx, key in enumerate(bundle.detailed_plan_keys, 1):
            rec = rec_by_key.get(key)
            if rec is None or not rec.plan_nodes:
                continue
            dur = _fmt_float(rec.elapsed_ms if rec.elapsed_ms is not None else rec.db_time_ms)
            reason = _fmt_reasons(rec)
            heading = (
                f"### 计划 {idx}：{escape_md_cell(rec.raw_start or rec.execution_key)}"
                f"（{reason}，耗时 {dur} ms）"
            )
            parts.append("")
            parts.append(render_plan_nodes_table(rec.plan_nodes, heading=heading))

    # Aggregate explicit gaps and ASP caveats (deduplicated)
    all_notes: list[str] = list(bundle.gaps)
    for rec in bundle.executions:
        for g in rec.gaps:
            if g not in all_notes:
                all_notes.append(g)
        if rec.asp_summary is not None and rec.asp_summary.note:
            if rec.asp_summary.note not in all_notes:
                all_notes.append(rec.asp_summary.note)
    if all_notes:
        parts.append("")
        parts.append("### 证据覆盖与缺口说明")
        parts.append("")
        for note in all_notes:
            parts.append(f"- {escape_md_cell(note)}")

    return "\n".join(parts) + "\n"
