"""观测数据源覆盖度与 WDR 走势:env.obs_coverage、env.wdr_coverage、env.wdr_load_series。

- obs_coverage:语句执行历史取 st.statement_history(保留期内、此刻可见);gs_asp 的样本时刻取 st.asp_times,
  每个样本时刻的行数取 model/realtime_asp.asp_counts(全库唯一口径)。row_cnt 是 pg_class.reltuples(系统表大约
  每半小时自动收集一次):按收集那一刻、保留期内的样本行数,等距抽样累加再放大(与 ANALYZE 抽样估算同性质),有数据时至少 1;
  最早 / 最晚取有行的样本时刻。各库统计重置取 st.stats_reset,numbackends 取 st.db_stat(会话以 st.sessions 为准)。
  备库上这条脚本读 statement_history(unlogged),backend 统一回 400。
- wdr_coverage / wdr_load_series:快照取 st.snapshots();走势里的时间模型取快照时刻的 st.time_model,库级计数取
  model/history_inst.db_totals(snap_summary_stat_database 全部库之和,与 wdr.* 家族同一口径)。
  快照表随复制同步,备库上看到的是主库拍的(env_fmt.primary_state)。
"""
from __future__ import annotations

import math
from typing import Any, Dict, List

from .. import noise
from ..model import health_cfg as hc, history_inst, realtime_asp
from . import _util as u
from . import projector
from .env_fmt import primary_state, to_char

_TEMPLATE_DBS = ("template0", "template1")
STAT_BUCKET = 1800.0          # 系统表自动收集的间隔(秒,待核实)
ASP_SAMPLE_BUDGET = 1500      # 估算 gs_asp 行数时最多抽多少个样本时刻
EDGE_PROBE = 30               # 找最早 / 最晚有行的样本时最多往里看几个


def _reltuples(count: int, *parts) -> int:
    """pg_class.reltuples 是上次收集时的估算:与此刻实数差百分之几,有行时至少 1。"""
    if count <= 0:
        return 0
    return max(1, int(round(noise.jitter(count, 0.035, "reltuples", *parts))))


def _stmt_row(st) -> Dict[str, Any]:
    recs = st.statement_history(st.t - st.retention.stmt_retention, st.t)
    starts = sorted(r.start for r in recs)
    bucket = math.floor(st.t / STAT_BUCKET)
    return {"src": "statement_history", "row_cnt": _reltuples(len(recs), "stmt", bucket),
            "earliest": to_char(st, starts[0]) if starts else "", "latest": to_char(st, starts[-1]) if starts else ""}


def _asp_rows_estimate(st, times) -> int:
    """样本时刻集合上 gs_asp 的总行数:等距抽样(最多 ASP_SAMPLE_BUDGET 个)求和再按步长放大。"""
    if not times:
        return 0
    step = max(1, int(math.ceil(len(times) / float(ASP_SAMPLE_BUDGET))))
    picked = times[::step]
    total = sum(sum(realtime_asp.asp_counts(st, x).values()) for x in picked)
    return int(round(total * len(times) / float(len(picked))))


def _edge_sample(st, times, reverse: bool):
    """最早(或最晚)一个有行的样本时刻;样本时刻没有活跃会话就没有行。"""
    seq = list(reversed(times)) if reverse else list(times)
    for x in seq[:EDGE_PROBE]:
        if sum(realtime_asp.asp_counts(st, x).values()) > 0:
            return x
    return None


def _asp_row(st) -> Dict[str, Any]:
    bucket = math.floor(st.t / STAT_BUCKET)
    stat_t = max(bucket * STAT_BUCKET, st.instance_start)          # 上一次自动收集的时刻
    keep = st.retention.asp_retention
    est = _asp_rows_estimate(st, st.asp_times(max(stat_t - keep, st.instance_start), stat_t))
    times = st.asp_times(max(st.t - keep, st.instance_start), st.t)
    first, last = _edge_sample(st, times, False), _edge_sample(st, times, True)
    return {"src": "gs_asp", "row_cnt": max(_reltuples(est, "asp", bucket), 1 if last is not None else 0),
            "earliest": to_char(st, first), "latest": to_char(st, last)}


def _reset_rows(st) -> List[Dict[str, Any]]:
    out = []
    for db in st.model.catalog.databases:
        if db.name in _TEMPLATE_DBS:
            continue
        out.append({"src": "stats_reset:%s" % db.name, "row_cnt": int(st.db_stat(db.name)["numbackends"]),
                    "earliest": to_char(st, st.stats_reset), "latest": to_char(st, st.instance_start)})
    return out


@projector("env.obs_coverage")
def obs_coverage(st, params):
    rows = [_stmt_row(st), _asp_row(st)] + _reset_rows(st)
    return sorted(rows, key=lambda r: r["src"])


@projector("env.wdr_coverage")
def wdr_coverage(st, params):
    snaps = primary_state(st).snapshots()
    if not snaps:
        return [{"total_snaps": 0, "min_snap_id": 0, "max_snap_id": 0, "earliest_ts": "", "latest_ts": "",
                 "snaps_24h": 0, "snaps_7d": 0}]
    return [{"total_snaps": len(snaps), "min_snap_id": snaps[0].id, "max_snap_id": snaps[-1].id,
             "earliest_ts": to_char(st, min(s.t for s in snaps)), "latest_ts": to_char(st, max(s.end_t for s in snaps)),
             "snaps_24h": sum(1 for s in snaps if s.t >= st.t - 86400), "snaps_7d": sum(1 for s in snaps if s.t >= st.t - 7 * 86400)}]


def _load_row(st, snap) -> Dict[str, Any]:
    tm = st.time_model(snap.t)
    db = history_inst.db_totals(st, snap.t)
    row = {"snapshot_id": snap.id, "start_ts": to_char(st, snap.t), "end_ts": to_char(st, snap.end_t),
           "db_time": hc.counter(tm["DB_TIME"]), "cpu_time": hc.counter(tm["CPU_TIME"]),       # 累计计数器向下取整,
           "data_io_time": hc.counter(tm["DATA_IO_TIME"]), "net_send_time": hc.counter(tm["NET_SEND_TIME"])}  # 同 snap_counters
    row.update({k: int(db[k]) for k in ("xact_commit", "xact_rollback", "blks_read", "blks_hit", "temp_bytes", "deadlocks")})
    return row


@projector("env.wdr_load_series")
def wdr_load_series(st, params):
    begin = u.p_int(params, "begin_snap", 0)
    end = u.p_int(params, "end_snap", 0)
    pst = primary_state(st)
    snaps = [s for s in pst.snapshots() if begin <= s.id <= end]
    return [_load_row(pst, s) for s in snaps[:500]]
