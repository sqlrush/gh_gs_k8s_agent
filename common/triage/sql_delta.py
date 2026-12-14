"""Top SQL 基线变化拆解(次数暴涨 vs 单次耗时恶化)、计划跳变识别与运维语句剥离。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import syscommit

_MAINT_SQL_RE = re.compile(
    r"^\s*(?:vacuum|analyze|create\s+(?:unique\s+)?index|reindex|cluster|copy\b|truncate\b|checkpoint\b)",
    re.I,
)
_RATIO_THRESHOLD = 2.0
# 会话设置与事务控制(v1.6.2):连接池与驱动每次都发,调用次数极大,累计榜第一常是 COMMIT —— 不作业务元凶。
# 例外是慢提交(平均耗时与调用次数都过 syscommit 的门槛):同步提交变慢时慢的恰恰是 COMMIT,照常参与排行。
_TXN_CONTROL_RE = re.compile(r"(?is)^\s*(?:begin|start\s+transaction|rollback|abort|savepoint|release\b|set\s)")


@dataclass(frozen=True)
class SqlDeltaItem:
    """单条重点 SQL 的增量变化与驱动归因。"""
    sql_id: str
    query_sample: str
    user_name: str
    cur_calls: int
    base_calls: Optional[int]
    cur_db_ms: float
    base_db_ms: Optional[float]
    delta_db_ms: Optional[float]
    cur_avg_ms: float
    base_avg_ms: Optional[float]
    calls_ratio: Optional[float]
    avg_time_ratio: Optional[float]
    driver: str                  # new_sql | calls_surge | per_call_slower | both | stable | recurring(recurring.py)
    delta_share_pct: Optional[float]
    is_new_sql: Optional[bool]
    plan_drifted: bool = False
    distinct_plans: Optional[int] = None
    is_maintenance: bool = False
    first_seen: str = ""
    cpu_ms: Optional[float] = None       # 只在问 CPU 时有:窗口对比里是窗口内 CPU,累计榜里是累计 CPU(cpu_rank)
    io_ms: Optional[float] = None
    # 前一天同时段的调用次数与单次耗时:只在 new_sql 经同期核对、改记 recurring 时有(recurring.py)
    prior_calls: Optional[int] = None
    prior_avg_ms: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sql_id": self.sql_id,
            "query_sample": self.query_sample,
            "user_name": self.user_name,
            "cur_calls": self.cur_calls,
            "base_calls": self.base_calls,
            "cur_db_ms": self.cur_db_ms,
            "base_db_ms": self.base_db_ms,
            "delta_db_ms": self.delta_db_ms,
            "cur_avg_ms": self.cur_avg_ms,
            "base_avg_ms": self.base_avg_ms,
            "calls_ratio": self.calls_ratio,
            "avg_time_ratio": self.avg_time_ratio,
            "driver": self.driver,
            "delta_share_pct": self.delta_share_pct if self.delta_db_ms is not None else None,
            "top_list_share_pct": self.delta_share_pct if self.driver == "cumulative" else None,
            "is_new_sql": self.is_new_sql,
            "plan_drifted": self.plan_drifted,
            "distinct_plans": self.distinct_plans,
            "is_maintenance": self.is_maintenance,
            "first_seen": self.first_seen,
            **({"cpu_ms": self.cpu_ms, "io_ms": self.io_ms} if self.cpu_ms is not None else {}),
            **({"prior_calls": self.prior_calls, "prior_avg_ms": self.prior_avg_ms}
               if self.prior_calls is not None else {}),
        }


def _f(val: Any) -> float:
    try:
        return float(str(val).strip())
    except (TypeError, ValueError):
        return 0.0


def _opt_ms(val: Any) -> Optional[float]:
    try:
        return round(float(str(val).strip()), 2) if val not in ("", None) else None
    except (TypeError, ValueError):
        return None


def _i(val: Any) -> int:
    return int(_f(val))


def is_maintenance_sql(query_text: str) -> bool:
    """识别 DDL/VACUUM/ANALYZE/COPY 等运维语句,避免误当业务慢 SQL 元凶。"""
    return bool(_MAINT_SQL_RE.match(str(query_text or "")))


def is_txn_control(query_text: str, avg_ms: Optional[float] = None, calls: Optional[float] = None) -> bool:
    """事务控制与会话设置(COMMIT / BEGIN / ROLLBACK / SET …)。COMMIT 慢到过门槛时不算(要照常入榜)。"""
    text = str(query_text or "")
    if syscommit.is_commit(text):
        return not syscommit.is_slow(avg_ms, calls)
    return bool(_TXN_CONTROL_RE.match(text))


def _excluded(query_text: str, avg_ms: Optional[float] = None, calls: Optional[float] = None) -> bool:
    return is_maintenance_sql(query_text) or is_txn_control(query_text, avg_ms, calls)


def classify_sql_driver(
    cur_calls: int,
    base_calls: int,
    cur_avg_ms: float,
    base_avg_ms: Optional[float],
) -> Tuple[str, Optional[float], Optional[float]]:
    """拆解单条 SQL 耗时变化由「调用次数暴涨」还是「单次变慢」驱动。"""
    if base_calls <= 0:
        return "new_sql", None, None
    c_ratio = round(cur_calls / base_calls, 2)
    a_ratio = round(cur_avg_ms / base_avg_ms, 2) if base_avg_ms is not None and base_avg_ms > 0 else None
    calls_up = c_ratio >= _RATIO_THRESHOLD
    avg_up = (a_ratio is not None and a_ratio >= _RATIO_THRESHOLD)
    if calls_up and avg_up:
        return "both", c_ratio, a_ratio
    if calls_up:
        return "calls_surge", c_ratio, a_ratio
    if avg_up:
        return "per_call_slower", c_ratio, a_ratio
    return "stable", c_ratio, a_ratio


def _drift_index(plan_drift_rows: Sequence[Mapping[str, Any]]) -> Dict[str, Mapping[str, Any]]:
    out: Dict[str, Mapping[str, Any]] = {}
    for r in plan_drift_rows:
        sid = str(r.get("unique_query_id") or r.get("sql_id") or "").strip()
        if sid:
            out[sid] = r
    return out


def _window_rows(sources: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    rows = []
    for source in sources:
        row = dict(source)
        if not row.get("sql_id"):
            continue
        try:
            calls, elapsed = int(row["cur_calls"]), float(row["cur_db_ms"])
            if calls <= 0 or elapsed < 0:
                continue
            row["cur_avg_ms"] = float(row.get("cur_avg_ms", elapsed / calls))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        try:
            base_calls, base_ms = int(row["base_calls"]), float(row["base_db_ms"])
            if base_calls < 0 or base_ms < 0 or (base_calls == 0 and base_ms != 0):
                raise ValueError
            row["delta_db_ms"] = float(row.get("delta_db_ms", elapsed - base_ms))
            row["base_avg_ms"] = float(row.get("base_avg_ms", base_ms / base_calls)) if base_calls else None
        except (KeyError, TypeError, ValueError, OverflowError):
            row.update(base_calls=None, base_db_ms=None, delta_db_ms=None, base_avg_ms=None)
        rows.append(row)
    return rows


def _compared_items(rows, drift_by_id, by_cpu=False) -> List[SqlDeltaItem]:
    """窗口对比。by_cpu 时带上窗口内 CPU 与数据 IO(cur_cpu_ms / cur_io_ms),排序按窗口内 CPU。"""
    items = []
    total = sum(max(0, r["delta_db_ms"]) for r in rows if r["delta_db_ms"] is not None
                and not _excluded(str(r.get("query_sample") or ""), r["cur_avg_ms"], r["cur_calls"]))
    for r in rows:
        sid = str(r["sql_id"]).strip()
        sample = str(r.get("query_sample") or "").strip()
        cur_calls, cur_avg = int(r["cur_calls"]), round(r["cur_avg_ms"], 2)
        delta = r["delta_db_ms"]
        maint = _excluded(sample, cur_avg, cur_calls)
        base_calls = base_ms = base_avg = share = new = c_ratio = a_ratio = None
        driver = "baseline_unobserved"
        if delta is not None:
            delta = round(delta, 2)
            base_calls, base_ms = int(r["base_calls"]), round(float(r["base_db_ms"]), 2)
            base_avg = round(r["base_avg_ms"], 2) if base_calls else None
            driver, c_ratio, a_ratio = classify_sql_driver(cur_calls, base_calls, cur_avg, base_avg)
            new = base_calls == 0
            share = round(100 * max(0, delta) / total, 1) if total and not maint else 0.0
        drift = drift_by_id.get(sid, {})
        n_plans = _i(drift["distinct_plans"]) if drift.get("distinct_plans") else None
        cpu = _opt_ms(r.get("cur_cpu_ms")) if by_cpu else None
        items.append(SqlDeltaItem(
            sql_id=sid, query_sample=sample[:120], user_name=str(r.get("user_name") or "").strip(),
            cur_calls=cur_calls, base_calls=base_calls, cur_db_ms=round(float(r["cur_db_ms"]), 2),
            base_db_ms=base_ms, delta_db_ms=delta, cur_avg_ms=cur_avg, base_avg_ms=base_avg,
            calls_ratio=c_ratio, avg_time_ratio=a_ratio, driver=driver, delta_share_pct=share,
            is_new_sql=new, plan_drifted=(n_plans is not None and n_plans > 1), distinct_plans=n_plans,
            is_maintenance=maint, first_seen=str(drift.get("first_seen") or ""),
            cpu_ms=cpu, io_ms=_opt_ms(r.get("cur_io_ms")) if cpu is not None else None,
        ))
    return items


def _cumulative_items(top_sql_rows, drift_by_id, by_cpu=False) -> List[SqlDeltaItem]:
    """累计榜。by_cpu 时按 CPU 时间排,占比也按榜内 CPU 时间算。"""
    items = []
    measure = "cpu_sec" if by_cpu else "total_sec"
    total_ms = sum(
        max(0.0, _f(r.get(measure)) * 1000.0)
        for r in top_sql_rows
        if not _excluded(str(r.get("query") or ""), _opt_ms(r.get("avg_ms")), _f(r.get("calls")))
    ) or 1.0
    for r in top_sql_rows:
        sid = str(r.get("unique_sql_id") or r.get("sql_id") or "").strip()
        sample = str(r.get("query") or "").strip()
        cur_ms = round(_f(r.get("total_sec")) * 1000.0, 2)
        cur_avg = round(_f(r.get("avg_ms")), 2)
        drift = drift_by_id.get(sid)
        d_plans = _i(drift["distinct_plans"]) if drift and drift.get("distinct_plans") else None
        maint = _excluded(sample, _opt_ms(r.get("avg_ms")), _f(r.get("calls")))
        cpu_ms = round(_f(r.get("cpu_sec")) * 1000.0, 2) if by_cpu else None
        share = 0.0 if maint else round(min(100.0, ((cpu_ms if by_cpu else cur_ms) / total_ms) * 100.0), 1)
        items.append(SqlDeltaItem(
            sql_id=sid,
            query_sample=sample[:120],
            user_name=str(r.get("user_name") or "").strip(),
            cur_calls=_i(r.get("calls")),
            base_calls=None,
            cur_db_ms=cur_ms,
            base_db_ms=None,
            delta_db_ms=None,
            cur_avg_ms=cur_avg,
            base_avg_ms=None,
            calls_ratio=None,
            avg_time_ratio=None,
            driver="cumulative",
            delta_share_pct=share,
            is_new_sql=False,
            plan_drifted=(d_plans is not None and d_plans > 1),
            distinct_plans=d_plans,
            is_maintenance=maint,
            first_seen=str(drift.get("first_seen") or "") if drift else "",
            cpu_ms=cpu_ms,
            io_ms=round(_f(r.get("io_sec")) * 1000.0, 2) if by_cpu else None,
        ))
    return items


def analyze_sql_deltas(
    compare_rows: Sequence[Mapping[str, Any]] = (),
    plan_drift_rows: Sequence[Mapping[str, Any]] = (),
    top_sql_rows: Sequence[Mapping[str, Any]] = (),
    *,
    limit: int = 8,
    by_cpu: bool = False,
    window_by_cpu: Optional[bool] = None,
) -> Tuple[SqlDeltaItem, ...]:
    """融合基线对比、计划跳变与实时 Top SQL,输出按业务增量贡献排序的 SQL 变化清单。

    by_cpu 管没有对比窗口时的累计榜(CPU 热点榜按 CPU 时间排);window_by_cpu 管窗口对比(增量清单)是否
    改按窗口内 CPU 排 —— 只在这次问的就是 CPU 时才该改(switches.cpu_asked),缺省随 by_cpu。"""
    drift_by_id = _drift_index(plan_drift_rows)
    observed = _window_rows(compare_rows)
    if observed:
        by_cpu = by_cpu if window_by_cpu is None else bool(window_by_cpu)
        items = _compared_items(observed, drift_by_id, by_cpu=by_cpu)
    else:
        complete = [row for row in top_sql_rows if (row.get("unique_sql_id") or row.get("sql_id")) and
                    all(row.get(key) not in ("", None) for key in ("calls", "avg_ms", "total_sec"))]
        by_cpu = by_cpu and bool(complete) and all(row.get("cpu_sec") not in ("", None) for row in complete)
        items = _cumulative_items(complete, drift_by_id, by_cpu=by_cpu)
    items.sort(key=lambda x: (x.is_maintenance, _unranked(x, by_cpu), -_rank(x), x.sql_id))
    return tuple(items[:max(0, int(limit))])


def _rank(item: SqlDeltaItem) -> float:
    """问 CPU 时按 CPU 时间(窗口内或累计);否则按窗口增量,没有对比窗口时按累计耗时。"""
    if item.cpu_ms is not None:
        return item.cpu_ms
    return item.delta_db_ms if item.delta_db_ms is not None else item.cur_db_ms


def _unranked(item: SqlDeltaItem, by_cpu: bool) -> bool:
    return item.cpu_ms is None if by_cpu else item.delta_db_ms is None
