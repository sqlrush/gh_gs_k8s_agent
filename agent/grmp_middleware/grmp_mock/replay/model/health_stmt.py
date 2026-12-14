"""语句级累计(dbe_perf.statement 口径)与按表写入(pg_stat_all_tables 口径)。

- 语句累计用核心的 st.sql_cum(负载积分 + 已执行完的明确会话步骤与作业运行,自实例启动,只算执行完的);
  不在本实例负载里的那些执行(剧本只写了正文的步骤等)按 st.executions 逐次加上,同一条正文归到同一个编号。
- 写入行数:SQL 的 tup_inserted / tup_updated / tup_deleted 单次字段;没写时取 tables 一节对各表作用之和。
- 按表写入:核心的表统计 st.table_stat(...).counters(已含逐次执行);最近一次写入时刻取负载与逐次执行里较晚的。
- 语句正文:核心 sqltext.normalize(dbe_perf.statement 的唯一口径);只有正文的语句编号见 text_sql_id。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace
from typing import Dict, Iterable, List, Optional, Tuple

from .. import noise, sqltext

_WRITE_KEYS = ("tup_inserted", "tup_updated", "tup_deleted")


def text_sql_id(text: str) -> int:
    """只有正文、没有编号的语句的 unique_sql_id:核心 sqltext.unique_sql_id 出来后用它;
    在那之前临时按归一后的正文求一个确定的编号(算法与将搬进核心的那份相同)。"""
    core = getattr(sqltext, "unique_sql_id", None)
    if core is not None:
        return int(core(text))
    return 1_000_000_000 + int(noise.unit("usql", sqltext.normalize(text).strip()) * 3_200_000_000)


@dataclass(frozen=True)
class StmtTotal:
    sql_id: int
    text: str
    user: str
    calls: float = 0.0
    elapsed_ms: float = 0.0
    cpu_ms: float = 0.0
    rows: float = 0.0
    ins: float = 0.0
    upd: float = 0.0
    dele: float = 0.0

    @property
    def written(self) -> float:
        return self.ins + self.upd + self.dele

    def settled(self) -> "StmtTotal":
        """负载按速率积分出来的次数带小数;视图里只有执行完的整次数,各累计量按同一比例收到这些次上(单次均值不变)。"""
        n = float(math.floor(self.calls + 1e-6))
        k = n / self.calls if self.calls > 0 else 0.0
        return replace(self, calls=n, elapsed_ms=self.elapsed_ms * k, cpu_ms=self.cpu_ms * k, rows=self.rows * k,
                       ins=self.ins * k, upd=self.upd * k, dele=self.dele * k)


def table_effect(sql, table: str) -> Dict[str, float]:
    eff = (sql.tables or {}).get(table) or {}
    return {k: float(eff.get(k, 0.0)) for k in _WRITE_KEYS}


def write_per_call(sql, t: float) -> Tuple[float, float, float]:
    """这条 SQL 每执行一次写入的行数(插入, 更新, 删除)。"""
    own = [sql.per_call(t, k) for k in _WRITE_KEYS] if sql.segments else [0.0, 0.0, 0.0]
    if any(own):
        return own[0], own[1], own[2]
    tot = [0.0, 0.0, 0.0]
    for table in sql.tables or {}:
        eff = table_effect(sql, table)
        tot = [tot[i] + eff[k] for i, k in enumerate(_WRITE_KEYS)]
    return tot[0], tot[1], tot[2]


def _load_total(st, sql) -> StmtTotal:
    cum = lambda k: st.sql_cum(sql, k)  # noqa: E731
    calls = cum("calls")
    own = [cum(k) for k in _WRITE_KEYS]
    if not any(own) and calls > 0:
        per = write_per_call(sql, st.t)
        own = [calls * p for p in per]
    return StmtTotal(sql.id, sqltext.normalize(sql.text), sql.user, calls, cum("ms"), cum("cpu_ms"), cum("rows"),
                     own[0], own[1], own[2])


_AGG_HEAD = re.compile(r"^\s*select\s+(count|sum|avg|max|min)\s*\(", re.I)


def _returned_rows(rec) -> float:
    """n_returned_rows:SELECT 返回给客户端的行数(增删改为 0)。没有单次行数时,不分组的聚合查询按 1 行。"""
    if rec.rows > 0:
        return float(rec.rows)
    text = rec.text or ""
    return 1.0 if _AGG_HEAD.match(text) and not re.search(r"\bgroup\s+by\b", text, re.I) else 0.0


def _add_record(cur: StmtTotal, rec, sql) -> StmtTotal:
    ins, upd, dele = write_per_call(sql, rec.start) if sql is not None else (0.0, 0.0, 0.0)
    return replace(cur, calls=cur.calls + 1, elapsed_ms=cur.elapsed_ms + rec.duration_ms,
                   cpu_ms=cur.cpu_ms + rec.cpu_ms, rows=cur.rows + _returned_rows(rec),
                   ins=cur.ins + ins, upd=cur.upd + upd, dele=cur.dele + dele)


def statement_totals(st) -> List[StmtTotal]:
    """本实例各语句自实例启动的累计(只含执行完的整次数)。按 unique_sql_id 聚合。"""
    out: Dict[int, StmtTotal] = {sql.id: _load_total(st, sql) for sql in st.sqls}
    wl = st.model.workload
    for rec in st.executions(st.instance_start, st.t):
        if rec.sql_id and rec.sql_id in out:          # 已在 st.sql_cum 里;只补上没有单次行数的那几次返回行数
            cur = out[rec.sql_id]
            out[rec.sql_id] = cur if rec.rows > 0 else replace(cur, rows=cur.rows + _returned_rows(rec))
            continue
        key = rec.sql_id or text_sql_id(rec.text)
        cur = out.get(key) or StmtTotal(key, sqltext.normalize(rec.text), rec.user)
        out[key] = _add_record(cur, rec, wl.by_id(rec.sql_id) if rec.sql_id else None)
    return [y for y in (x.settled() for x in out.values()) if y.calls >= 1]


# -- 按表写入 ---------------------------------------------------------------------

def _writes(sql, table: str) -> bool:
    return sql is not None and table in (sql.tables or {}) and any(table_effect(sql, table).values())


def _exec_last_change(st, table: str, t: float) -> Optional[float]:
    wl = st.model.workload
    ends = [rec.finish for rec in st.executions(st.stats_reset, t)
            if rec.sql_id and _writes(wl.by_id(rec.sql_id), table)]
    return max(ends) if ends else None


def _load_last_change(st, table: str, t: float) -> Optional[float]:
    """负载里写这张表的语句最近一次执行的时刻:此刻还在写就是刚才,停了就是最后一段的结尾。"""
    best = None
    for sql in st.sqls:
        if not _writes(sql, table):
            continue
        for seg in sql.segments:
            if seg.rate <= 0 or seg.t0 > t or seg.t1 <= st.stats_reset:
                continue
            gap = min(1.0 / seg.rate, 600.0)
            end = min(t - noise.unit("ldc", table, sql.id, int(t)) * gap, seg.t1)
            best = end if best is None else max(best, end)
    return best


@dataclass(frozen=True)
class TableWrites:
    table: str
    ins: float
    upd: float
    dele: float
    last_change: Optional[float]

    @property
    def total(self) -> float:
        return self.ins + self.upd + self.dele


def table_writes(st, table: str, t: Optional[float] = None) -> TableWrites:
    tt = st.t if t is None else t
    c = st.table_stat(table, tt).counters          # 表统计统一口径(核心 tablestats),与 env / vacuum 同源
    lasts = [x for x in (_exec_last_change(st, table, tt), _load_last_change(st, table, tt)) if x is not None]
    return TableWrites(table, c["n_tup_ins"], c["n_tup_upd"], c["n_tup_del"], max(lasts) if lasts else None)


def tables_written(st, tables: Iterable) -> List[TableWrites]:
    """这些表(catalog 的 Table)此刻的按表写入,顺序同输入。"""
    return [table_writes(st, t.qualified) for t in tables]
