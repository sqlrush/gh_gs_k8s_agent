"""登录环境画像的运行态部分:env.app_connections、env.os_runtime、env.scheduled_jobs、env.top_tables。

- app_connections:st.sessions(此刻 pg_stat_activity,去掉本条脚本自己的连接)按库 / 账号 / 应用 / 地址 / 状态分组;
  连接时长取 backend_start,空闲时长取 state_change,事务时长取 xact_start,clock_timestamp() 即此刻。
- os_runtime:model/env_host.py(CPU 忙核数对时间积分,主机规格取 host 一节)。
- scheduled_jobs:model/env_jobs.py(世界的 scheduled_jobs 一节);作业运行期间的会话由 model/env_jobsession.py
  登记进 state.SESSION_SOURCES(本模块导入它即完成登记),所以 st.sessions 里同一时刻能看到那条作业线程。
- top_tables:本库各表的大小取 catalog,统计取核心 st.table_stat(model/tablestats.py,各家族同一口径);
  表级参数与此刻存在的表取 model/env_tablestats.py。
"""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

from ..model import env_host, env_jobs, env_tablestats
from ..model import env_jobsession  # noqa: F401  导入即把库内作业会话登记进 state.SESSION_SOURCES
from . import _util as u
from . import projector
from .env_fmt import epoch_secs, to_char

_GROUP_KEYS = ("datname", "usename", "app_name", "client_ip", "state")


def _group_key(v) -> Tuple[str, str, str, str, str]:
    return (v.db or "", v.user or "", v.app or "", v.client_addr or "local", v.state or "unknown")


def _group_row(st, key, views) -> Dict[str, Any]:
    xacts = [st.t - v.xact_start for v in views if v.xact_start is not None]
    ages = [st.t - v.backend_start for v in views]
    idles = [st.t - v.state_change for v in views if v.state == "idle"]
    row = dict(zip(_GROUP_KEYS, key))
    row.update(conn_cnt=len(views), max_xact_sec=epoch_secs(max(xacts)) if xacts else 0,
               oldest_conn_sec=epoch_secs(max(ages)), newest_conn_sec=epoch_secs(min(ages)),
               max_idle_sec=epoch_secs(max(idles)) if idles else 0)
    return row


@projector("env.app_connections")
def app_connections(st, params):
    limit = u.p_int(params, "limit", 50)
    groups: Dict[Tuple[str, ...], List] = {}
    for v in st.sessions:
        if v.key == st.self_view.key:          # WHERE pid <> pg_backend_pid()
            continue
        groups.setdefault(_group_key(v), []).append(v)
    rows = [_group_row(st, k, vs) for k, vs in groups.items()]
    rows.sort(key=lambda r: (-r["conn_cnt"], tuple(r[k] for k in _GROUP_KEYS)))
    return rows[:max(0, limit)]


@projector("env.os_runtime")
def os_runtime(st, params):
    vals = env_host.os_runtime(st, st.t, st.sessions)
    rows = []
    for name in sorted(vals):
        val = vals[name]
        # value 列是 numeric,真库里只有 LOAD 带小数(/proc/loadavg 两位);基线样例都是整数行,
        # 按样例推出的小数位是 0,LOAD 若交给格式化层会被抹成整数 —— 这一行按真库文本直接给出
        rows.append({"name": name, "value": "%.2f" % val if name == "LOAD" else int(val)})
    return rows


def _job_row(st, s: env_jobs.JobState) -> Dict[str, Any]:
    job = s.job
    last = s.last
    nxt = env_jobs.DISABLED_NEXT_TEXT if s.status == "d" else to_char(st, s.next_start)
    return {"job_id": job.job_id, "job_name": job.name, "dbname": job.db, "log_user": job.user,
            "job_status": s.status, "is_enabled": 0 if s.status == "d" else 1, "interval_expr": job.interval_expr,
            "last_start": to_char(st, last.start if last else None), "last_end": to_char(st, last.end if last else None),
            "next_run": nxt, "failure_count": s.failure_count}


@projector("env.scheduled_jobs")
def scheduled_jobs(st, params):
    limit = u.p_int(params, "limit", 50)
    states = [env_jobs.state_at(j, st.t) for j in env_jobs.jobs(st.model.doc)]
    rows = [_job_row(st, s) for s in states if s is not None]
    rows.sort(key=lambda r: r["job_id"])
    return rows[:max(0, limit)]


def _table_row(st, table) -> Dict[str, Any]:
    s = st.table_stat(table.qualified)
    return {"schema_name": table.schema, "table_name": table.name, "total_bytes": int(table.total_bytes(st.t)),
            "table_bytes": int(table.heap_bytes(st.t)), "est_rows": int(s.reltuples), "relpages": int(s.relpages),
            "n_live_tup": s.n_live_tup, "n_dead_tup": s.n_dead_tup,
            "seq_scan": int(s.counters.get("seq_scan", 0)), "idx_scan": int(s.counters.get("idx_scan", 0)),
            "index_cnt": len(table.live_indexes(st.t)), "reloptions": env_tablestats.reloptions(table),
            "last_vac": to_char(st, s.last_any_vacuum), "last_ana": to_char(st, s.last_any_analyze)}


@projector("env.top_tables")
def top_tables(st, params):
    limit = u.p_int(params, "limit", 20)
    rows = [_table_row(st, t) for t in env_tablestats.tables_of(st)]
    rows.sort(key=lambda r: (-r["total_bytes"], r["schema_name"], r["table_name"]))
    return rows[:max(0, limit)]
