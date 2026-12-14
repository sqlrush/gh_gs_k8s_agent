"""诊断家族 v1.7.0 新增的三条分钟级走势:diag.asp_wait_series、diag.asp_sql_series、diag.stmt_hist_series。

- asp_wait_series / asp_sql_series:落表的活跃会话采样(gs_asp)按分钟摊开,与 diag.asp_app_series 同一批样本、同一批会话
  (model/history_asp):每分钟的采样时刻数相同,按等待事件 / 按语句的行数之和 = 按应用的行数之和。
  gs_asp 在主库写、复制到备库,备库上读到的是主库的(wdr_state)。
  event:等锁为锁类型,轻量锁 / IO 为事件名,STATUS 类为状态名(如 wait wal sync),在 CPU 上为 none。
  按语句的只取时段内采样最多的前 top 条(按次数降序、编号升序);某分钟有采样、但前 top 条一条都没采到时给一行
  sql_id = 0、sample_rows = 0;query_sample 是归一后的正文(gs_asp.unique_query)前 80 个字符。
- stmt_hist_series:statement_history(保留期内、此刻可见)里开始时刻在时段内的执行,按开始时刻的本地分钟归桶;
  is_slow_sql 按 log_min_duration_statement 判(默认 'OFF,L0' 只记慢语句,这时条数基本等于慢语句数);
  db_time / cpu_time / data_io_time / lock_wait_time 取这次执行的各项(微秒取整,与 wdr.plan_in_window 同口径)。
  备库上读 statement_history 由 backend 统一回 400。
数值列(round(…, 2))给两位小数的 Decimal,与真库 numeric 的文本一致。
"""
from __future__ import annotations

import decimal
from typing import Dict, Hashable, List, Tuple

from ..model import history_asp as ha
from ..sqltext import normalize as normalize_sql
from . import _util as u
from . import projector
from .wdr_common import limit_of, sec, time_param, wdr_state

QUERY_SAMPLE_LEN = 80
_LATE_FINISH_S = 6 * 3600.0
_CENT = decimal.Decimal("0.01")
DEFAULT_SLOW_MS = 1000.0


def num2(num: int, den: int = 1) -> decimal.Decimal:
    """round(num / den, 2),按 numeric 精确相除再四舍五入到两位(真库 numeric 的文本总带两位小数)。"""
    if not den:
        return decimal.Decimal(0).quantize(_CENT)
    return (decimal.Decimal(int(num)) / decimal.Decimal(int(den))).quantize(_CENT, rounding=decimal.ROUND_HALF_UP)


def _avg(rows: int, points: int) -> decimal.Decimal:
    return num2(rows, points)


# -- 按等待事件 -------------------------------------------------------------------------------

@projector("diag.asp_wait_series")
def asp_wait_series(st, params):
    a, b = time_param(st, params, "begin_time"), time_param(st, params, "end_time")
    limit = limit_of(params, "limit", 1000)
    ws = wdr_state(st)
    rows = []
    for minute, points, waits in ha.minute_groups(ws, a, b, ha.wait_event):
        items = sorted(waits.items(), key=lambda x: (-x[1], x[0])) or [("", 0)]
        for event, cnt in items:
            rows.append({"minute_ts": sec(st, minute), "wait_event": event, "sample_rows": cnt,
                         "sample_points": points, "avg_active": _avg(cnt, points)})
            if len(rows) >= limit:
                return rows
    return rows


# -- 按语句 -----------------------------------------------------------------------------------

def _sql_key(view) -> Hashable:
    return (int(view.sql_id or 0), normalize_sql(view.query)[:QUERY_SAMPLE_LEN])


def _merge_by_id(groups: Dict[Hashable, int]) -> Dict[int, Tuple[int, str]]:
    """{(语句号, 正文): 行数} → {语句号: (行数, 最小的正文)};语句号为 0 的不算。"""
    out: Dict[int, Tuple[int, str]] = {}
    for (sid, text), cnt in groups.items():
        if sid == 0:
            continue
        old = out.get(sid)
        out[sid] = (cnt, text) if old is None else (old[0] + cnt, min(old[1], text))
    return out


def _top_ids(minutes, top: int) -> List[int]:
    totals: Dict[int, int] = {}
    for _m, _p, groups in minutes:
        for sid, (cnt, _text) in groups.items():
            totals[sid] = totals.get(sid, 0) + cnt
    return sorted(totals, key=lambda k: (-totals[k], k))[:max(0, top)]


@projector("diag.asp_sql_series")
def asp_sql_series(st, params):
    a, b = time_param(st, params, "begin_time"), time_param(st, params, "end_time")
    limit, top = limit_of(params, "limit", 1000), u.p_int(params, "top", 10)
    ws = wdr_state(st)
    minutes = [(m, p, _merge_by_id(g)) for m, p, g in ha.minute_groups(ws, a, b, _sql_key)]
    keep = set(_top_ids(minutes, top))
    rows = []
    for minute, points, groups in minutes:
        hits = sorted(((sid, v) for sid, v in groups.items() if sid in keep), key=lambda x: (-x[1][0], x[0]))
        for sid, (cnt, text) in hits or [(0, (0, ""))]:
            rows.append({"minute_ts": sec(st, minute), "sql_id": sid, "sample_rows": cnt, "sample_points": points,
                         "avg_active": _avg(cnt, points), "query_sample": text})
            if len(rows) >= limit:
                return rows
    return rows


# -- 语句历史 -----------------------------------------------------------------------------------

def _us(ms: float) -> int:
    return int(ms * 1000)


def _bucket(st, recs, slow_ms: float) -> Dict[float, List[int]]:
    """按开始时刻的本地分钟:[条数, 慢语句数, db_time, cpu_time, data_io_time, lock_wait_time](后四项微秒)。"""
    out: Dict[float, List[int]] = {}
    for r in recs:
        acc = out.setdefault(ha.minute_floor(st, r.start), [0, 0, 0, 0, 0, 0])
        vals = (1, 1 if r.duration_ms >= slow_ms else 0, _us(r.duration_ms), _us(r.cpu_ms), _us(r.io_ms),
                _us(r.lock_ms))
        for i, v in enumerate(vals):
            acc[i] += v
    return out


def _slow_ms(st) -> float:
    try:
        return float(st.param("log_min_duration_statement", str(int(DEFAULT_SLOW_MS))) or DEFAULT_SLOW_MS)
    except ValueError:
        return DEFAULT_SLOW_MS


@projector("diag.stmt_hist_series")
def stmt_hist_series(st, params):
    a, b = time_param(st, params, "begin_time"), time_param(st, params, "end_time")
    limit = limit_of(params, "limit", 1000)
    recs = [r for r in st.statement_history(a, b + _LATE_FINISH_S) if a <= r.start <= b]
    rows = []
    for minute, (cnt, slow, db, cpu, io, lock) in sorted(_bucket(st, recs, _slow_ms(st)).items()):
        rows.append({"minute_ts": sec(st, minute), "stmt_cnt": cnt, "slow_cnt": slow,
                     "avg_ms": num2(db, cnt * 1000), "total_ms": num2(db, 1000), "cpu_ms": num2(cpu, 1000),
                     "io_ms": num2(io, 1000), "lock_ms": num2(lock, 1000)})
    return rows[:max(0, limit)]
