"""会话内存上下文(gs_session_memory_detail):把一个会话的内存字节数精确拆成各上下文,分项之和 = 会话内存。

- 常驻部分(会话内存 − 执行部分)按 memvac.memory.contexts 的份额拆:元数据缓存(LocalSysCache*)、计划缓存
  (CachedPlan / CachedPlanSource,每个计划一个 8–12 KB 的上下文,单独成行)、存储(StorageTopMemoryContext)、
  线程顶层、小上下文汇总(TempSmallContextGroup,usedsize 记的是合并进来的小上下文个数,剧本 MEM-2)。
- 执行部分按 memvac.sql_mem.<sql_id>.contexts 拆;没写的按 SQL 文本猜:ExecutorState / ExprContext /
  PortalHeapMemory,带 ORDER BY 的加 TupleSort main,带 GROUP BY / 聚合的加 AggContext,带 JOIN 的加
  HashJoin_<线程号>、HashTableContext、HashBatchContext。(上下文名与父子关系按 openGauss 源码,待核实)
- 计划缓存展开成逐个上下文只在 expand=True 时做(gs_session_memory_detail 的明细);按名字求和时不展开,
  两种口径的 totalsize / freesize / usedsize 之和完全相同。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Sequence, Tuple

from .. import noise
from .memvac_cfg import CtxShare, SqlCtx, of as cfg_of
from .memvac_mem import SessionMem, session_mems

_EACH_BYTES = 10240
_SMALL_CTX_BYTES = 1180
_EXEC_FREE = {"ExecutorState": 0.456, "HashBatchContext": 0.016, "TupleSort main": 0.05, "AggContext": 0.12}
_RE_AGG = re.compile(r"\b(GROUP\s+BY|COUNT\s*\(|SUM\s*\(|AVG\s*\(|MAX\s*\(|MIN\s*\()", re.I)


@dataclass(frozen=True)
class Ctx:
    name: str
    parent: str
    total: int
    free: int
    used: int          # TempSmallContextGroup 记个数(剧本 MEM-2)


def _free_of(total: int, ratio: float, *key: object) -> int:
    return min(total, int(total * ratio * (0.85 + 0.3 * noise.unit("ctx-free", *key))))


def _each(name: str, parent: str, total: int, free: int, key: str) -> List[Ctx]:
    """一组 8–12 KB 的计划上下文,大小之和 = total,空闲之和 = free。"""
    n = max(1, total // _EACH_BYTES)
    sizes = noise.split_int(total, [0.8 + 0.4 * noise.unit("each", key, name, i) for i in range(n)], "each-s", key, name)
    frees = noise.split_int(free, sizes, "each-f", key, name)
    return [Ctx(name, parent, s, f, s - f) for s, f in zip(sizes, frees) if s > 0]


def _group(c: CtxShare, total: int, key: str, expand: bool) -> List[Ctx]:
    if total <= 0:
        return []
    free = _free_of(total, c.free, key, c.name)
    if c.form == "each" and expand:
        return _each(c.name, c.parent, total, free, key)
    if c.form == "count":
        count = max(1, total // int(_SMALL_CTX_BYTES * (0.85 + 0.3 * noise.unit("small", key))))
        return [Ctx(c.name, c.parent, total, free, count)]
    return [Ctx(c.name, c.parent, total, free, total - free)]


def _default_exec(text: str) -> Tuple[SqlCtx, ...]:
    up = " ".join(text.upper().split())
    out = [SqlCtx("PortalHeapMemory", "PortalMemory", 0.06, None), SqlCtx("ExecutorState", "PortalHeapMemory", 0.52, None),
           SqlCtx("ExprContext", "ExecutorState", 0.07, None)]
    if "ORDER BY" in up:
        out.append(SqlCtx("TupleSort main", "ExecutorState", 0.22, None))
    if _RE_AGG.search(up):
        out.append(SqlCtx("AggContext", "ExecutorState", 0.12, None))
    if " JOIN " in up:
        out += [SqlCtx("HashJoin_{pid}", "ExecutorState", 0.04, None),
                SqlCtx("HashTableContext", "HashJoin_{pid}", 0.2, None),
                SqlCtx("HashBatchContext", "HashTableContext", 0.08, None)]
    return tuple(out)


def _exec_specs(st, sm: SessionMem) -> Sequence[SqlCtx]:
    v = sm.view
    if v.tags.get("mem_ctx"):                             # 扩展 job_session_memory:作业会话写明的拆法
        return v.tags["mem_ctx"]
    return cfg_of(st).sql_mem.get(v.sql_id) or _default_exec(v.query)


def _exec_part(st, sm: SessionMem) -> List[Ctx]:
    total = sm.exec_bytes
    if total <= 0:
        return []
    specs = list(_exec_specs(st, sm))
    pid = str(sm.view.pid)
    fixed, budget = [], total
    for s in specs:                                       # 固定值按先后占用,超出执行部分的截掉
        if s.mb is None:
            fixed.append(None)
            continue
        take = min(budget, int(round(s.mb * 1024 * 1024)))
        fixed.append(take)
        budget -= take
    shares = [s.share if f is None else 0.0 for s, f in zip(specs, fixed)]
    split = noise.split_int(budget, shares, "exec", sm.sessid) if any(shares) else [0] * len(specs)
    sizes = [f if f is not None else x for f, x in zip(fixed, split)]
    sizes[0] += total - sum(sizes)                        # 全是固定值且没占满时余量记在第一项,之和 = 执行部分
    out = []
    for s, size in zip(specs, sizes):
        if size <= 0:
            continue
        name, parent = s.name.replace("{pid}", pid), s.parent.replace("{pid}", pid)
        free = _free_of(size, _EXEC_FREE.get(s.name, 0.1), sm.sessid, s.name)
        out.append(Ctx(name, parent, size, free, size - free))
    return out


def session_contexts(st, sm: SessionMem, expand: bool = True) -> List[Ctx]:
    """一个会话的全部上下文;totalsize 之和 == round(mem_mb × 1 MB)。"""
    shares = cfg_of(st).contexts
    base = sm.total_bytes - sm.exec_bytes
    sizes = noise.split_int(base, [c.share for c in shares], "ctx", sm.sessid)
    out: List[Ctx] = []
    for c, size in zip(shares, sizes):
        out.extend(_group(c, size, sm.sessid, expand))
    out.extend(_exec_part(st, sm))
    return out


def context_totals(st) -> Dict[str, Tuple[int, int, int]]:
    """按上下文名求和(gs_session_memory_detail 按 contextname 分组):名字 → (totalsize, freesize, usedsize)。"""
    cache = st.__dict__.setdefault("_memvac_cache", {})
    if "ctx_totals" in cache:
        return cache["ctx_totals"]
    acc: Dict[str, List[int]] = {}
    for sm in session_mems(st):
        for c in session_contexts(st, sm, expand=False):
            slot = acc.setdefault(c.name, [0, 0, 0])
            slot[0] += c.total
            slot[1] += c.free
            slot[2] += c.used
    cache["ctx_totals"] = {k: (v[0], v[1], v[2]) for k, v in acc.items()}
    return cache["ctx_totals"]
