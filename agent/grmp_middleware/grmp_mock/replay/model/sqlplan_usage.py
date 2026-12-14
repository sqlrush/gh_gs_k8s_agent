"""索引级扫描次数(pg_stat_user_indexes.idx_scan,自统计重置)的全库唯一口径。health / sqlreview / proctune 都调这里。

    index_scans(st, index_name, t=None) -> float

把表计数器里的 idx_scan(st.table_counters,负载积分 + 逐次执行)按各 SQL 扫这张表时用的索引分下去:
  - 每条 SQL 对这张表每执行一次的 idx_scan 与表计数器同一份(aggregates._table_rate_keys);
  - 用哪条索引:sql.tables[表].index 点名的优先;否则看这条 SQL 的计划(sqlplan_engine.plan_tree,与 EXPLAIN、
    执行历史同源)里扫这张表的索引;计划没走索引或规划不了(长尾 SQL 常见),按 WHERE 里连续出现的索引前导列认,
    一样多时主键优先、再按索引小的;一列都对不上用主键(没有主键用第一条索引);
  - 时间按「这张表的索引集合变化(建 / 删索引)、世界 plans 小节分段切换、分段条件里点名的表做统计收集」切段,
    每段的选择按段首那一刻定,不随 t 变 → 各索引计数随 t 只增不减;同一张表此刻存在的各索引之和 = 表的 idx_scan
    (删掉的索引在 pg_stat_user_indexes 里没有行,它名下的次数随之消失,与真库一致)。
每段的选择跨请求缓存(键是模型、实例、SQL、表、段首时刻),几百条长尾 SQL 首次约一两秒,之后是查表。
"""
from __future__ import annotations

import bisect
import re
from typing import Dict, List, Optional, Sequence, Tuple

from .aggregates import _table_rate_keys
from .catalog import Index, Table
from .sqlplan_auto import PlanError
from .sqlplan_spec import entries
from .sqlplan_sqltext import shape
from .sqlplan_stats import find_table

_CHOICE: Dict[Tuple, Tuple[object, Optional[str]]] = {}
_CHOICE_MAX = 200_000
_COND_OPS = ("=", ">=", "<=", ">", "<", "in", "between")


def index_scans(st, index_name: str, t: Optional[float] = None) -> float:
    tt = st.t if t is None else t
    ix = st.model.catalog.index(index_name)
    if ix is None:
        return 0.0
    return table_scans(st, "%s.%s" % (ix.schema, ix.table), tt).get(ix.name.lower(), 0.0)


def table_scans(st, qualified: str, t: float) -> Dict[str, float]:
    """这张表各索引(含已删的)自统计重置到 t 的扫描次数,键是小写索引名。一次请求内缓存。"""
    cache = st.__dict__.setdefault("_sqlplan_usage", {})
    key = (qualified.lower(), t)
    if key not in cache:
        cache[key] = _compute(st, st.model.catalog.require_table(qualified), t)
    return cache[key]


def _compute(st, table: Table, t: float) -> Dict[str, float]:
    out = {i.name.lower(): 0.0 for i in table.indexes}
    wl, origin = st.model.workload, st.stats_reset
    for sql in wl.on(st.inst.name):
        per = _per_call(sql, table)
        if per <= 0:
            continue
        cuts = _cuts(st, sql, table, origin, t)
        prev = wl.cum(sql, "calls", origin, cuts[0]) if cuts[0] > origin else 0.0
        for a, b in zip(cuts, cuts[1:] + [t]):
            cur = wl.cum(sql, "calls", origin, b)
            _add(out, _choice(st, sql, table, a), (cur - prev) * per)
            prev = cur
    for rec in st.executions(origin, t):
        sql = wl.by_id(rec.sql_id) if rec.sql_id else None
        per = _per_call(sql, table) if sql is not None else 0.0
        if per > 0:
            cuts = _cuts(st, sql, table, origin, t)
            seg = cuts[max(0, bisect.bisect_right(cuts, rec.start) - 1)]
            _add(out, _choice(st, sql, table, seg), per)
    return out


def _add(out: Dict[str, float], name: Optional[str], value: float) -> None:
    if name is not None and value:
        out[name] = out.get(name, 0.0) + value


def _per_call(sql, table: Table) -> float:
    if table.qualified not in (sql.tables or {}):
        return 0.0
    return float(_table_rate_keys(sql, table.qualified).get("idx_scan", 0.0))


# ---------------------------------------------------------------- 切段

def _cuts(st, sql, table: Table, origin: float, t: float) -> List[float]:
    """[origin, t] 内选择可能变化的时刻(含 origin),升序。"""
    marks = {x for i in table.indexes for x in (i.created, i.dropped) if x is not None}
    marks |= _spec_marks(st, sql)
    return [origin] + sorted(x for x in marks if origin < x < t)


def _spec_marks(st, sql) -> set:
    entry = entries(st.model.doc).get(sql.id)
    if not entry:
        return set()
    doc, out = st.model.doc, set()
    for var in entry.get("variants") or []:
        when = var.get("when") or {}
        out |= {doc.at(when[k]) for k in ("from", "until") if k in when}
        for key in ("analyzed_after", "analyzed_before"):
            for tname in (when.get(key) or {}):
                tb = find_table(st, str(tname))
                spec = st.model.table_stats.get(tb.qualified) if tb is not None else None
                if spec is not None:
                    out |= {x for k in ("last_analyze", "last_autoanalyze") for x in spec.events.get(k, ())}
    return out


# ---------------------------------------------------------------- 选索引

def _choice(st, sql, table: Table, at: float) -> Optional[str]:
    key = (id(st.model), st.inst.name, sql.id, table.qualified, round(at, 6))
    hit = _CHOICE.get(key)
    if hit is not None and hit[0] is st.model:
        return hit[1]
    name = _pick(st, sql, table, at + 1e-3)
    if len(_CHOICE) >= _CHOICE_MAX:
        _CHOICE.clear()
    _CHOICE[key] = (st.model, name)
    return name


def _pick(st, sql, table: Table, at: float) -> Optional[str]:
    live = table.live_indexes(at)
    if not live:
        return None
    by_name = {i.name.lower(): i for i in live}
    named = str(((sql.tables or {}).get(table.qualified) or {}).get("index", "")).lower()
    if named in by_name:
        return named
    planned = _planned(st, sql, table, at)
    if planned in by_name:
        return planned
    return _by_columns(sql.text, table, live, at).name.lower()


def _planned(st, sql, table: Table, at: float) -> Optional[str]:
    from . import sqlplan_engine as eng          # 引擎经 health 间接 import 本模块,这里晚一点导入免得成环
    if sql.kind not in eng.PLANNABLE:
        return None
    req = eng.Request(text=sql.text, sql_id=sql.id, t=at, user=sql.user, db=sql.db, custom=True)
    try:
        root = eng.plan_tree(st, req)
    except (PlanError, KeyError, ValueError):     # 规划不了的语句退回按条件列认
        return None
    return _index_on(root, table.name.lower())


def _index_on(node, relname: str) -> Optional[str]:
    """计划里扫这张表的索引:索引扫描节点自己带;位图堆扫描取它下面的位图索引扫描。"""
    if (node.relation or "").lower() == relname:
        if node.index:
            return node.index.lower()
        sub = _bitmap_index(node)
        if sub is not None:
            return sub
    for child in node.children:
        hit = _index_on(child, relname)
        if hit is not None:
            return hit
    return None


def _bitmap_index(node) -> Optional[str]:
    for child in node.children:
        if child.kind.endswith("Bitmap Index Scan") and child.index:
            return child.index.lower()
        hit = _bitmap_index(child)
        if hit is not None:
            return hit
    return None


def _cond_columns(text: str, table: Table) -> List[str]:
    """WHERE 里以 = / 范围 / IN / BETWEEN 出现、属于这张表的列(小写)。"""
    try:
        sh = shape(text)
    except (ValueError, IndexError):
        sh = None
    cols = {c.lower() for c, _t in table.columns}
    if sh is not None and sh.preds:
        aliases = {r.alias.lower() for r in sh.tables if r.name.split(".")[-1].lower() == table.name.lower()}
        return [p.column.lower() for p in sh.preds
                if p.op.lower() in _COND_OPS and p.column.lower() in cols
                and (not p.alias or p.alias.lower() in aliases or len(sh.tables) == 1)]
    parts = re.split(r"\bwhere\b", text, maxsplit=1, flags=re.I)
    where = parts[1] if len(parts) > 1 else ""
    return [c for c in cols if re.search(r"\b%s\s*(?:=|>=|<=|>|<|\bin\b|\bbetween\b)" % re.escape(c), where, re.I)]


def _matched(cond: Sequence[str], index: Index) -> int:
    n = 0
    for col in index.cols:
        if col.lower() not in cond:
            break
        n += 1
    return n


def _by_columns(text: str, table: Table, live: Sequence[Index], at: float) -> Index:
    cond = _cond_columns(text, table)
    best = sorted(live, key=lambda i: (-_matched(cond, i), not i.primary, i.size.value(at), i.name))[0]
    if _matched(cond, best) == 0:
        return next((i for i in live if i.primary), live[0])
    return best
