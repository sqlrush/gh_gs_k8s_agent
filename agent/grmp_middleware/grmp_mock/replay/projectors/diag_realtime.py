"""确证与处置风险(实时部分):diag.xact_rollback_risk、diag.table_impact。

xact_rollback_risk(查 pid 或 sessionid):
- held_locks = pg_locks 里这个会话已授予的锁(含表锁带出来的索引锁、虚拟事务号锁、事务号锁);
- write_locks:脚本把 AccessShare / RowShare 以外的都算写锁,虚拟事务号上的 ExclusiveLock 也算在内,
  所以只读会话是 1 不是 0(00-总览「内核行为约定」);
- direct_waiters 按 pg_thread_wait_status.block_sessionid 数:LCK-3 里 A 挡 1 个(B),B 挡 160 个(排在它后面的业务会话);
- used_mem_mb 取会话内存(与 memanalyze 的会话内存同源)。
table_impact(names):按 relname 精确匹配(脚本用 string_to_array 切逗号,不去空格、区分大小写)。体积取目录
(总大小 = 本体 + 索引 + TOAST,与 env / change_track 同源;分区表的本体是各分区之和,待核实),表统计取核心
State.table_stat(活死元组、计数器、reltuples、自动清理次数),reloptions 同 env 家族。
"""
from __future__ import annotations

from ..model import realtime_locks as rl
from ..model import realtime_rows as rr
from ..model.realtime_stats import live_tables, table_facts
from . import _util as u
from . import projector


def _risk_row(st, v):
    held = rl.held_by(st, v)
    return {"pid": v.pid, "sessionid": v.sessionid, "datname": v.db, "usename": v.user, "app_name": v.app,
            "state": v.state, "xact_sec": rr.age_int(st, v.xact_start), "state_sec": rr.age_int(st, v.state_change),
            "held_locks": len(held), "write_locks": rl.write_lock_count(held),
            "direct_waiters": rl.blocked_count(st, v), "used_mem_mb": int(round(v.mem_mb)),
            "query_sample": v.query[:160]}


@projector("diag.xact_rollback_risk")
def xact_rollback_risk(st, params):
    target = u.p_int(params, "pid", 0)
    hits = [v for v in st.sessions if v.pid == target or v.sessionid == target]
    return [_risk_row(st, v) for v in hits[:5]]


def _impact_row(st, tbl):
    f = table_facts(st, tbl)
    ts, c = f.stat, f.stat.counters
    cnt = (lambda k: int(c.get(k, 0.0)))
    return {"schema_name": tbl.schema, "table_name": tbl.name, "total_bytes": int(tbl.total_bytes(st.t)),
            "heap_bytes": int(tbl.heap_bytes(st.t)), "idx_bytes": int(tbl.index_bytes(st.t)),
            "est_rows": int(ts.reltuples), "n_live_tup": ts.n_live_tup, "n_dead_tup": ts.n_dead_tup,
            "seq_scan": cnt("seq_scan"), "seq_tup_read": cnt("seq_tup_read"), "idx_scan": f.idx_scan or 0,
            "n_tup_ins": cnt("n_tup_ins"), "n_tup_upd": cnt("n_tup_upd"), "n_tup_del": cnt("n_tup_del"),
            "n_tup_hot_upd": cnt("n_tup_hot_upd"), "autovac_cnt": ts.autovacuum_count, "reloptions": f.reloptions,
            "index_cnt": f.index_cnt, "fk_out_cnt": f.fk_out, "fk_in_cnt": f.fk_in}


@projector("diag.table_impact")
def table_impact(st, params):
    names = set(str(params.get("names") or "").split(","))         # 原样切,不去空格(string_to_array 语义)
    return [_impact_row(st, t) for t in live_tables(st) if t.name in names][:100]
