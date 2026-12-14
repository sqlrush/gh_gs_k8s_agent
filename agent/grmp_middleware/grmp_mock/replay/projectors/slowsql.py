"""慢 SQL:slowsql.slow_sql(按真实 SQL 读 dbe_perf.statement,不是 statement_history)。

数据:model/history_stmt.counters_at(此刻,本实例)—— 与 topsql.top_sql 同一来源,但不按语句汇总:
dbe_perf.statement 每个 (语句, 节点, 执行用户) 一行,这里也一行一行地过滤、排序。
- 平均耗时 = total_elapse_time / n_calls / 1000(毫秒)。openGauss 的整数除法返回小数(SELECT 2/3 得 0.666…),
  所以过滤、排序、avg_ms 都按小数算(GaussDB 商用版在 postgres 库上的兼容模式待核实)。
- last_updated:该行最近一次执行完的时刻(负载还在跑就是刚才,停了就是最后一段的结尾;会话 / 作业取完成时刻)。
- query 列:归一后的全文压空白截 180 字,不剥注释(脚本的写法)。
- 备库上照样能跑(dbe_perf.statement 是实例内存态,备库只有自己的只读语句)。
"""
from __future__ import annotations

from ..model import history_stmt as hs
from ..model.history_text import collapse
from . import _util as u
from . import projector
from .wdr_common import limit_of, round_half_up, time_param


@projector("slowsql.slow_sql")
def slow_sql(st, params):
    threshold = u.p_float(params, "threshold_ms", 0.0)
    begin = time_param(st, params, "begin_time")
    limit = limit_of(params, "limit", 50)
    picked = []
    for c in hs.counters_at(st):
        calls = c.get("calls")
        if calls <= 0 or c.last_updated is None or c.last_updated < begin:
            continue
        avg_us = c.get("elapsed_us") / calls
        if avg_us / 1000.0 > threshold:
            picked.append((avg_us, c))
    picked.sort(key=lambda x: (-x[0], x[1].sql_id, x[1].user))
    rows = []
    for avg_us, c in picked[:limit]:
        rows.append({"unique_sql_id": str(c.sql_id), "query": collapse(c.query, 180), "calls": c.get("calls"),
                     "avg_ms": round_half_up(avg_us / 1000.0, 2),
                     "total_sec": round_half_up(c.get("elapsed_us") / 1e6, 2),
                     "cpu_sec": round_half_up(c.get("cpu_us") / 1e6, 2), "rows": c.get("rows"), "user_name": c.user})
    return rows
