"""过程级统计排行:topproc.top_procs(pg_stat_user_functions ⋈ pg_proc ⋈ pg_namespace)。

数据:model/proc_stats.stats_rows —— 本库(dbName)、本实例,自统计重置(或 track_functions 打开)起的累计,
只增不减;调用次数取整到已完成的次数,耗时保留两位小数(脚本里的 ROUND(…, 2))。来源与口径见那个模块的说明:
顶层 CALL 与 Top SQL 里那条 CALL 同一口径,嵌套调用的耗时同时计入父过程的总耗时,父过程自身耗时扣掉子过程。
排序只认技能白名单里的三种(s.total_time / s.self_time / s.calls,DESC|ASC),同值按函数 OID。
"""
from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Tuple

from ..model import proc_stats, proc_world
from . import projector
from ._util import p_int, p_str

_ORDER_RE = re.compile(r"^\s*s\.(total_time|self_time|calls)\s*(asc|desc)?\s*$", re.I)
_SORT_KEY = {"total_time": "total_ms", "self_time": "self_ms", "calls": "calls"}
DEFAULT_LIMIT = 50


def completed_calls(calls: float) -> int:
    """累计调用次数 → 已完成的整数次(连续口径的小数部分是还没结束的那一次)。"""
    return int(math.floor(calls + 1e-6))


def _order(raw: str) -> Tuple[str, bool]:
    m = _ORDER_RE.match(raw or "")
    if not m:
        return "total_ms", True
    return _SORT_KEY[m.group(1).lower()], (m.group(2) or "asc").lower() == "desc"


def proc_rows(st) -> List[Dict[str, Any]]:
    """本库的 pg_stat_user_functions 各行(按 OID),供排行与别的脚本共用。"""
    out = []
    for proc, stat in proc_stats.stats_rows(st, proc_world.of(st.model), st.db):
        calls = completed_calls(stat.calls)
        if calls < 1:
            continue
        out.append({"nspname": proc.schema, "proname": proc.name, "calls": calls,
                    "total_ms": round(stat.total_ms, 2), "self_ms": round(stat.self_ms, 2), "_oid": proc.oid})
    return out


@projector("topproc.top_procs")
def top_procs(st, params):
    key, desc = _order(p_str(params, "order"))
    limit = max(0, p_int(params, "limit", DEFAULT_LIMIT))
    rows = proc_rows(st)
    rows.sort(key=lambda r: r["_oid"])
    rows.sort(key=lambda r: r[key], reverse=desc)
    return [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows[:limit]]
