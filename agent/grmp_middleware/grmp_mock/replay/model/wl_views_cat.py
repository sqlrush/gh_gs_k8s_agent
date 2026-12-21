"""白名单通用回答(v1.7.3 rc5)· 目录与作业、WDR 快照类视图:pg_stats、pg_proc、pg_job / pg_job_proc、
snapshot.snapshot / snapshot.snap_global_config_settings。

按申请导入的条目(ext.*)常读这几类:列统计的高频值(通用计划估算偏差)、过程 / 函数的定义与易变性、库内作业调的过程、
两次快照之间改过的参数。都与我方脚本同源:
  - pg_stats:model/sqlplan_colstats.pg_stats(t 时刻前最近一次收集的那份;世界 tables[].column_stats 逐列覆盖),
    与 sqltune / proctune 的列统计逐字相同;没收集过的表没有行。只列本库此刻存在的用户表。
  - pg_proc:model/proc_world(世界 procedures 一节)本库此刻已建好的过程 / 函数。provolatile 取世界 procedures[] 的
    可选键 volatility(immutable / stable / volatile,或 i / s / v),没写按内核默认 'v'(没声明易变性的一律 VOLATILE)。
    类型 OID 一类(prorettype、proargtypes …)给不出,留空。
  - pg_job / pg_job_proc:model/env_jobs(世界 scheduled_jobs 一节)此刻的状态,与 env.scheduled_jobs 同一份;
    运行中的作业 current_postgres_pid 与 pg_stat_activity 里那条作业线程同号(model/env_jobsession)。
  - snapshot.snapshot:State.snapshots()(与 wdr.snapshots 同一口径,快照表随复制同步,备库看到的是主库拍的);
    snapshot.snap_global_config_settings:每个快照时刻的实例级参数表(model/env_params.instance_rows,
    与 change.config_diff 同一份),列名是 pg_settings 的列加 snap_ 前缀。
"""
from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..identity import oid_for
from . import env_jobs, env_params, proc_catalog, sqlplan_colstats, wl_columns
from .env_tablestats import tables_of
from .session_types import thread_id
from .wl_views_acct import role_oid
from .wl_views_tbl import ns_oid

VOLATILITY = {"immutable": "i", "stable": "s", "volatile": "v", "i": "i", "s": "s", "v": "v"}
DEFAULT_VOLATILE = "v"
DISABLED_NEXT = _dt.datetime(4000, 1, 1)      # 停用作业的 next_run_date(与 env_jobs.DISABLED_NEXT_TEXT 同一时刻)
JOB_NAMESPACE = "public"
_MODES = {"in": "i", "out": "o", "inout": "b"}
LOOKBACK_RUNS = 400


def _complete(view: str, values: Dict[str, Any]) -> Dict[str, Any]:
    """按视图的全部列补齐(给不出的列为空)。"""
    return {c: values.get(c) for c in wl_columns.names(view)}


# -- pg_stats ----------------------------------------------------------------------------------------

def stats_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    out = []
    for table in tables_of(st):
        for c in sqlplan_colstats.pg_stats(st, table, st.t):
            out.append(_complete("pg_stats", {
                "schemaname": table.schema, "tablename": table.name, "attname": c.attname, "inherited": False,
                "null_frac": float(c.null_frac or 0.0), "avg_width": int(c.avg_width),
                "n_distinct": float(c.n_distinct), "n_dndistinct": 0.0, "most_common_vals": c.most_common_vals or None,
                "most_common_freqs": c.most_common_freqs or None, "histogram_bounds": c.histogram_bounds or None,
                "correlation": None if c.correlation is None else float(c.correlation)}))
    return out


# -- pg_proc -----------------------------------------------------------------------------------------

def _split_args(args: str) -> List[str]:
    """形参写法按顶层逗号切开(类型里的 numeric(10,2) 不切)。"""
    parts, depth, cur = [], 0, []
    for ch in args or "":
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
            continue
        cur.append(ch)
    tail = "".join(cur).strip()
    return [p for p in parts + [tail] if p]


def parse_args(args: str) -> List[Tuple[str, str]]:
    """[(模式 i/o/b, 形参名)];只写了类型的形参名为空串。"""
    out = []
    for item in _split_args(args):
        words = item.split()
        mode = "i"
        if len(words) > 1 and words[0].lower() in _MODES:
            mode, words = _MODES[words[0].lower()], words[1:]
        name = words[0] if len(words) > 1 else ""
        out.append((mode, name))
    return out


def volatility(proc) -> str:
    raw = str((proc.extra or {}).get("volatility", "")).strip().lower()
    return VOLATILITY.get(raw, DEFAULT_VOLATILE)


def _array(items: Sequence[str]) -> Optional[str]:
    return "{%s}" % ",".join(items) if items else None


def _proc_row(st, p) -> Dict[str, Any]:
    args = parse_args(p.args)
    names = [n for _m, n in args]
    modes = [m for m, _n in args]
    return _complete("pg_proc", {
        "oid": p.oid, "proname": p.name, "pronamespace": ns_oid(p.schema), "proowner": role_oid(st, p.owner),
        "prolang": oid_for("language", p.lang or "plpgsql"), "procost": 100.0, "prorows": 0.0, "provariadic": 0,
        "protransform": "-", "proisagg": False, "proiswindow": False, "prosecdef": False, "proleakproof": False,
        "proisstrict": False, "proretset": False, "provolatile": volatility(p),
        "pronargs": sum(1 for m in modes if m != "o"), "pronargdefaults": 0,
        "proargnames": _array(names) if any(names) else None,
        "proargmodes": _array(modes) if any(m != "i" for m in modes) else None,
        "prosrc": p.body, "fencedmode": False, "proshippable": False, "propackage": bool(p.package),
        "prokind": "p" if p.kind == "procedure" else "f",
        "propackageid": oid_for("package", p.schema, p.package) if p.package else 0, "proisprivate": False})


def proc_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    return [_proc_row(st, p) for p in proc_catalog.procs_in(st)]


# -- pg_job / pg_job_proc ----------------------------------------------------------------------------

def _local(st, t: Optional[float]) -> Optional[_dt.datetime]:
    return None if t is None else st.local(t).replace(microsecond=0)


def _last_success(job: env_jobs.JobDef, t: float) -> Optional[env_jobs.Run]:
    """t 时刻之前最近一次成功结束的运行(往前最多看 LOOKBACK_RUNS 次;早于作业建立的不算)。"""
    k = job.index_at(t)
    for i in range(k, k - LOOKBACK_RUNS, -1):
        r = job.run(i)
        if r.start < job.since:
            return None
        if r.ok and r.end <= t:
            return r
    return None


def _first_start(job: env_jobs.JobDef) -> float:
    """作业建立后第一次开始执行的时刻(pg_job.start_date)。"""
    k = job.index_at(job.since)
    first = job.run(k)
    return first.start if first.start >= job.since else job.run(k + 1).start


def _job_row(st, s: env_jobs.JobState) -> Dict[str, Any]:
    job, last, run = s.job, s.last, s.running
    primary = st.model.doc.primary()
    pid = thread_id("pgjob", primary.name, job.name, round(run.start, 3)) if run is not None else None
    ok = _last_success(job, st.t)
    return {"job_id": job.job_id, "current_postgres_pid": pid, "log_user": job.user, "priv_user": job.user,
            "dbname": job.db, "node_name": primary.node_name, "job_status": s.status,
            "start_date": _local(st, _first_start(job)),
            "next_run_date": DISABLED_NEXT if s.status == "d" else _local(st, s.next_start),
            "failure_count": s.failure_count, "interval": job.interval_expr,
            "last_start_date": _local(st, last.start if last else None),
            "last_end_date": _local(st, last.end if last else None),
            "last_suc_date": _local(st, ok.end if ok else None),
            "this_run_date": _local(st, run.start if run else None), "nspname": JOB_NAMESPACE,
            "job_name": job.name, "end_date": DISABLED_NEXT, "enable": s.status != "d", "failure_msg": None}


def _job_states(st) -> List[env_jobs.JobState]:
    states = [env_jobs.state_at(j, st.t) for j in env_jobs.jobs(st.model.doc)]
    return sorted((s for s in states if s is not None), key=lambda s: s.job.job_id)


def job_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    return [_job_row(st, s) for s in _job_states(st)]


def job_proc_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    return [{"job_id": s.job.job_id, "what": s.job.what, "job_name": s.job.name} for s in _job_states(st)]


# -- WDR 快照 ----------------------------------------------------------------------------------------

def _primary(st):
    """快照表在主库的 postgres 库里,随复制同步:备库上看到的是主库拍的(与 wdr.*、change.config_diff 同一口径)。"""
    from ..projectors.env_fmt import primary_state      # 延迟导入:projectors 包导入时也要用 model
    return primary_state(st)


def snapshot_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    pst = _primary(st)
    return [{"snapshot_id": s.id, "start_ts": _local(st, s.t), "end_ts": _local(st, s.end_t)} for s in pst.snapshots()]


_SNAP_COLS = ("unit", "category", "short_desc", "context", "vartype", "source", "min_val", "max_val", "enumvals",
              "boot_val", "reset_val")


def _config_row(snap_id: int, node: str, r: env_params.ParamRow) -> Dict[str, Any]:
    meta = {"snap_" + c: getattr(r, c) or None for c in _SNAP_COLS}
    return _complete("snap_global_config_settings", {
        **meta, "snapshot_id": snap_id, "snap_node_name": node, "snap_name": r.name, "snap_setting": r.setting})


def config_rows(st, _ctx=None) -> List[Dict[str, Any]]:
    """每个快照时刻的实例级参数(snapshot_id × 参数),与 change.config_diff 逐快照取的同一份。"""
    pst = _primary(st)
    node = pst.model.doc.primary().node_name
    return [_config_row(snap.id, node, r) for snap in pst.snapshots() for r in env_params.instance_rows(pst, snap.t)]
