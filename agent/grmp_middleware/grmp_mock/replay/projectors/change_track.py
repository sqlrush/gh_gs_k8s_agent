"""变更追溯:change.config_diff、change.recent_ddl、change.recent_stats。

- config_diff:两个 WDR 快照时刻的实例级参数表(model/env_params.py,与 config.settings 同一份元数据与现值规则)逐项比较;
  任一快照不存在则无行(脚本里两个 EXISTS)。快照表随复制同步,备库上一样。
- recent_ddl:本库 pg_object(model/env_objects.py):表与索引来自 catalog(created / dropped / modified),
  过程、包、视图来自 objects 一节;DROP 不留痕迹、CREATE / DROP INDEX 不刷新表的 mtime(00-总览内核行为约定)。
- recent_stats:本库 pg_stat_user_tables 的 last_*(核心 st.table_stat,与 env.top_tables 及各家族同一口径);
  total_bytes = 本体 + 索引 + TOAST。备库上统计收集器不记清理 / 收集,无行。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from ..model import env_objects, env_params, env_tablestats
from ..model.tablestats import TableStat
from . import _util as u
from . import projector
from .env_fmt import primary_state, to_char

ABSENT = "<absent>"


def _snap_params(st, snap) -> Dict[str, env_params.ParamRow]:
    return {r.name: r for r in env_params.instance_rows(st, snap.t)}


@projector("change.config_diff")
def config_diff(st, params):
    pst = primary_state(st)
    b, e = pst.snapshot(u.p_int(params, "begin_snap", 0)), pst.snapshot(u.p_int(params, "end_snap", 0))
    if b is None or e is None:
        return []
    old, new = _snap_params(pst, b), _snap_params(pst, e)
    out: List[Dict[str, Any]] = []
    for name in sorted(set(old) | set(new)):
        ro, rn = old.get(name), new.get(name)
        if ro is not None and rn is not None and ro.setting == rn.setting:
            continue
        ref = rn or ro
        out.append({"param_name": name, "old_val": ro.setting if ro else ABSENT, "new_val": rn.setting if rn else ABSENT,
                    "unit": ref.unit, "context": ref.context})
    return out[:200]


@projector("change.recent_ddl")
def recent_ddl(st, params):
    hours = u.p_int(params, "hours", 24)
    limit = u.p_int(params, "limit", 50)
    rows = []
    for o in env_objects.recent(st, hours)[:max(0, limit)]:
        rows.append({"object_type": o.object_type, "schema_name": o.schema or "-", "object_name": o.name,
                     "creator": o.creator or "-", "ctime": to_char(st, o.ctime), "mtime": to_char(st, o.mtime),
                     "is_primary": o.is_primary})
    return rows


def _stats_row(st, table, s: TableStat) -> Dict[str, Any]:
    return {"schema_name": table.schema, "table_name": table.name, "total_bytes": int(table.total_bytes(st.t)),
            "n_live_tup": s.n_live_tup, "n_dead_tup": s.n_dead_tup, "last_analyze": to_char(st, s.last_analyze),
            "last_autoanalyze": to_char(st, s.last_autoanalyze), "last_vacuum": to_char(st, s.last_vacuum),
            "last_autovacuum": to_char(st, s.last_autovacuum)}


def _last_any(s: TableStat) -> Optional[float]:
    """GREATEST(四个 last_*),空值不参与(脚本里 COALESCE 成 1970 年)。"""
    hits = [v for v in (s.last_any_analyze, s.last_any_vacuum) if v is not None]
    return max(hits) if hits else None


@projector("change.recent_stats")
def recent_stats(st, params):
    hours = u.p_int(params, "hours", 24)
    limit = u.p_int(params, "limit", 50)
    since = st.t - hours * 3600.0          # clock_timestamp() - hours,clock_timestamp() 即此刻
    hits = []
    for table in env_tablestats.tables_of(st):
        s = st.table_stat(table.qualified)
        last = _last_any(s)
        if last is not None and last >= since:
            hits.append((last, table, s))
    hits.sort(key=lambda x: (-x[0], x[1].schema, x[1].name))
    return [_stats_row(st, t, s) for _, t, s in hits[:max(0, limit)]]
