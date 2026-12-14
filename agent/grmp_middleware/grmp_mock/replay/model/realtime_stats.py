"""实时类(realtime 家族)用到的统计口径:库级统计、后台写、表统计、等待事件分类。
能取核心的都取核心(State.db_stat / bgwriter / table_stat / wait_totals),这里只做整形与补核心没有的几样;
别的家族需要同一个数时直接 import(同一事实处处一致)。

内存分布(memory_node_detail)不在这里:与 gs_total_memory_detail 同一本账,归 model/memvac_mem.py。

世界文件(本题按需写):
  tables[].foreign_keys: [acct.t_account]     # 本表引用的表(出外键数);入外键数 = 别的表引用本表的个数
  表的 reloptions 照 model/env_tablestats.py(tables[].reloptions),表统计照 model/tablestats.py(tables[].stats)。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from . import env_tablestats
from .catalog import Table
from .session_types import STATUS_KIND, wait_for_event

# -- 等待事件分类(SQL 归一化用核心 replay/sqltext.normalize)------------------------------------

def wait_class(event: str) -> str:
    """等待事件 → dbe_perf.wait_events.type。与 health.live_waits 同一条规则(session_types.wait_for_event),
    认不出的事件落 STATUS 类、被各脚本的 STATUS 过滤掉。"""
    return wait_for_event(event).event_type or STATUS_KIND


def primary_state(st):
    """主库上同一时刻的 State。WDR 快照表在主库写、经日志复制到备库,备库上读到的就是主库的快照(待核实)。"""
    if not st.is_standby:
        return st
    from ..state import State
    return State(st.model, st.model.doc.primary().name, st.t, st.db, st.local, st.script_sql)


# -- 库级统计(pg_stat_database)与后台写(pg_stat_bgwriter):都取核心 State.db_stat / State.bgwriter ----------

def db_row(st, db: str) -> Dict[str, Any]:
    """perf.db_stat 的一行(核心 db_stat 口径,整数化)。"""
    d = st.db_stat(db)
    read, hit = int(d["blks_read"]), int(d["blks_hit"])
    return {"datname": db, "numbackends": int(d["numbackends"]), "xact_commit": int(d["xact_commit"]),
            "xact_rollback": int(d["xact_rollback"]), "blks_read": read, "blks_hit": hit,
            "hit_ratio": round(hit * 100.0 / (hit + read), 2) if hit + read else None,
            "tup_returned": int(d["tup_returned"]), "tup_fetched": int(d["tup_fetched"]),
            "deadlocks": int(d["deadlocks"]), "conflicts": int(d["conflicts"])}


def db_rows(st) -> List[Dict[str, Any]]:
    return [db_row(st, d.name) for d in st.model.catalog.databases]


_BGW_INT = ("checkpoints_timed", "checkpoints_req", "buffers_checkpoint", "buffers_clean", "maxwritten_clean",
            "buffers_backend", "buffers_backend_fsync", "buffers_alloc")


def bgwriter_row(st) -> Dict[str, Any]:
    """perf.bgwriter 的一行:计数取整,写盘 / 同步耗时(毫秒)保留三位小数。"""
    b = st.bgwriter()
    row = {k: int(b[k]) for k in _BGW_INT}
    row.update(checkpoint_write_time=round(float(b["checkpoint_write_time"]), 3),
               checkpoint_sync_time=round(float(b["checkpoint_sync_time"]), 3),
               stats_reset=st.local(b["stats_reset"]).replace(microsecond=0))
    return row


# -- 表统计(pg_stat_user_tables / pg_class):核心 State.table_stat + 本模块补的索引数、外键数 --------------------

@dataclass(frozen=True)
class TableFacts:
    table: Table
    stat: Any                      # tablestats.TableStat(核心统一口径)
    index_cnt: int
    reloptions: str
    fk_out: int
    fk_in: int

    @property
    def idx_scan(self) -> Optional[int]:
        """表上没有索引时 pg_stat_user_tables.idx_scan 为空。"""
        return int(self.stat.counters["idx_scan"]) if self.index_cnt else None


def _fk_in(st, tbl: Table) -> int:
    names = {tbl.qualified.lower(), tbl.name.lower()}
    return sum(1 for other in st.model.catalog.tables
               for ref in (other.extra.get("foreign_keys") or []) if str(ref).lower() in names)


def live_tables(st, db: Optional[str] = None) -> List[Table]:
    """本库(默认 st.db)此刻已经存在的用户表,按 oid。"""
    return env_tablestats.tables_of(st, db)


def table_facts(st, tbl: Table) -> TableFacts:
    return TableFacts(table=tbl, stat=st.table_stat(tbl.qualified), index_cnt=len(tbl.live_indexes(st.t)),
                      reloptions=env_tablestats.reloptions(tbl), fk_out=len(tbl.extra.get("foreign_keys") or []),
                      fk_in=_fk_in(st, tbl))
