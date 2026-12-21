"""库内作业(pg_job)运行会话的内存曲线与上下文拆分(扩展 job_session_memory,默认关闭)。

作业会话(model/env_jobsession.py)平时只有约 9.5 MB 的常驻内存;写了 session_memory 的作业,在曲线起点所在的那次运行里,
会话内存按曲线走,超出常驻的部分算「正在执行」的那部分,按 contexts 拆成内存上下文(gs_session_memory_detail):

  scheduled_jobs:
    - name: job_stmt_export
      ...
      session_memory:
        mem_mb: [[D0 10:30:04, 9.6], [D0 10:30:12, 1046], [T+20m, 125000]]   # 场景时刻;线性插值;作用于曲线起点所在的那次运行
        contexts:                    # 执行部分怎么拆:share 占执行部分的比例,mb 是固定值(优先);写法同 memvac.sql_mem
          - {name: SPI Proc, parent: ThreadTopMemoryContext, share: 0.993}
          - {name: ExecutorState, parent: PortalHeapMemory, share: 0.007}

动态内存账(gs_total_memory_detail)、按会话的内存(session_memory)、上下文明细都从同一条会话视图来,三处自洽;
会话峰值取这次运行开始以来曲线的最大值。没写 session_memory 的作业与原来完全一样。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Tuple

from .. import series
from ..series import Curve
from ..world import WorldError
from .memvac_cfg import SqlCtx

KEY = "session_memory"
FLAG = "job_session_memory"


@dataclass(frozen=True)
class JobMem:
    curve: Curve
    contexts: Tuple[SqlCtx, ...]

    @property
    def start(self) -> float:
        return self.curve.points[0][0]


def _contexts(raw: Any, name: str) -> Tuple[SqlCtx, ...]:
    out = []
    for c in raw or []:
        if not isinstance(c, Mapping) or "name" not in c:
            raise WorldError("作业 %s 的 session_memory.contexts 的元素要写 name:%r" % (name, c))
        out.append(SqlCtx(name=str(c["name"]), parent=str(c.get("parent", "ExecutorState")),
                          share=float(c.get("share", 0.0)), mb=float(c["mb"]) if "mb" in c else None))
    return tuple(out)


def parse(doc, raw: Any, name: str) -> Optional[JobMem]:
    """scheduled_jobs[].session_memory → JobMem;没写返回 None。"""
    if raw is None:
        return None
    if not isinstance(raw, Mapping) or "mem_mb" not in raw:
        raise WorldError("作业 %s 的 session_memory 要写成 {mem_mb: 曲线, contexts: [...]}:%r" % (name, raw))
    curve = series.parse(raw["mem_mb"], doc.question_clock)
    if not curve.points:
        raise WorldError("作业 %s 的 session_memory.mem_mb 曲线是空的" % name)
    return JobMem(curve=curve, contexts=_contexts(raw.get("contexts"), name))


def applies(mem: Optional[JobMem], run_start: float, run_end: float) -> bool:
    """曲线起点落在这次运行里(开始 ≤ 起点 < 结束)。"""
    return mem is not None and run_start <= mem.start < run_end


def session_fields(mem: JobMem, run_start: float, t: float, base_mb: float) -> Tuple[float, Mapping[str, Any]]:
    """(会话内存 MB, 给内存账用的 tags):mem_base 是常驻部分,mem_peak 是本次运行以来的峰值,mem_ctx 是执行部分的拆法。"""
    now = max(base_mb, mem.curve.value(t))
    peak = max(now, mem.curve.max_between(max(run_start, mem.start), t)) if t > mem.start else now
    return now, {"mem_base": base_mb, "mem_peak": peak, "mem_ctx": mem.contexts}
