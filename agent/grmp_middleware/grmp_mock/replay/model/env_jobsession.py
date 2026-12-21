"""库内定时作业(pg_job)运行时的会话:作业每跑一次,运行期间 pg_stat_activity 里多一条作业线程。

登记进 state.SESSION_SOURCES,让 pg_stat_activity、pg_locks、gs_asp 采样、各家族的会话计数看到的是同一条。
作业的定义与每次运行的起止取 model/env_jobs.py(世界的 scheduled_jobs 一节),与 env.scheduled_jobs 的
last_start / last_end / job_status 同一份。

会话形态(openGauss 源码 job_worker 的写法,GaussDB 商用版待核实):
  - 只在主库上跑;停用的作业、建立之前的时刻没有会话;
  - kind = job(不算进连接池);application_name = JobWorker(待核实);没有客户端(client_addr 空、client_port 为空);
  - usename / datname 取作业的 log_user / dbname;query 是作业的 what;每次运行起一条线程:
    backend_start = query_start = xact_start = 本次开始,state = active;
  - 等待按 CPU 与读数据文件拆分(逐秒确定性抽样,读文件约占 45%,待核实)。
key 用 pgjob: 前缀(job: 前缀是核心「应用侧定时任务」的,别的家族按它去找 actors.jobs)。
"""
from __future__ import annotations

import math
import weakref
from typing import List, Tuple

from .. import noise
from ..state import SESSION_SOURCES
from . import env_jobs, job_memory
from .session_types import CPU, SessionView, lw_thread_id, thread_id, wait_for_event

APP = "JobWorker"
BACKEND_TYPE = "job worker"
IO_SHARE = 0.45
_CACHE: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _jobs_of(model) -> Tuple[env_jobs.JobDef, ...]:
    """按世界缓存作业定义(世界编译一次、只读);写错的作业定义照样报出来。"""
    defs = _CACHE.get(model)
    if defs is None:
        defs = tuple(env_jobs.jobs(model.doc))
        _CACHE[model] = defs
    return defs


def _wait(job: env_jobs.JobDef, run: env_jobs.Run, t: float):
    u = noise.unit("pgjob-wait", job.name, round(run.start, 3), math.floor(t))
    return wait_for_event("DataFileRead") if u < IO_SHARE else CPU


def view_of(job: env_jobs.JobDef, run: env_jobs.Run, instance: str, t: float) -> SessionView:
    start = run.start
    mem = noise.jitter(9.5, 0.2, "pgjob-mem", job.name)
    tags = {"pg_job": job.job_id, "job_name": job.name, "backend_type": BACKEND_TYPE}
    if job_memory.applies(job.mem, run.start, run.end):         # 扩展 job_session_memory:这次运行的内存曲线
        mem, extra = job_memory.session_fields(job.mem, run.start, t, mem)
        tags.update(extra)
    return SessionView(key="pgjob:%s:%.3f" % (job.name, start), kind="job", instance=instance,
                       pid=thread_id("pgjob", instance, job.name, round(start, 3)),
                       lwtid=lw_thread_id("pgjob", instance, job.name, round(start, 3)), app=APP, user=job.user,
                       db=job.db, client_addr="", client_port=-1, backend_start=start, state="active",
                       query=job.what, sql_id=0, query_start=start, state_change=start, xact_start=start,
                       wait=_wait(job, run, t), mem_mb=mem, tags=tags)


def job_sessions(model, instance: str, t: float) -> List[SessionView]:
    """state.SESSION_SOURCES 的一项:(model, 实例, 时刻) → 此刻在跑的库内作业会话。"""
    if model.doc.instance(instance).is_standby:
        return []
    out = []
    for job in _jobs_of(model):
        run = env_jobs.running_run(job, t)
        if run is not None:
            out.append(view_of(job, run, instance, t))
    return out


if job_sessions not in SESSION_SOURCES:
    SESSION_SOURCES.append(job_sessions)
