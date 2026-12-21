"""累计统计视图的计数列(v1.7.2 rc7):自统计重置以来一直累加的计数,与同一族的分项。只用标准库。

两处用到,口径只此一份:
  · 写作素材(common/evidence/readings.py):这类读数后面注明起算时刻(按 reset_scope 取对应视图自己的重置时刻),
    同一行同一族的几项并排成分项对比;
  · 白名单申请检查(common/wl/propose_check.py):SQL 输出里有按原因拆开的同一族几项计数(CAUSE_SPLITS)时,判读规则要写成分项之间的对比。
列名取自 PostgreSQL / openGauss 的累计统计视图(数据库、冲突、表、索引、IO、后台写、函数、语句统计),不针对具体问题。
"""
from __future__ import annotations

import re
from typing import Dict, Iterable, List

COUNTER = re.compile(
    r"^(?:confl_[a-z_]+|xact_(?:commit|rollback)|deadlocks|conflicts|temp_(?:files|bytes)"
    r"|(?:heap_|idx_|toast_|tidx_)?blks_(?:read|hit)|tup_(?:returned|fetched|inserted|updated|deleted)"
    r"|n_tup_(?:ins|upd|del|hot_upd)|seq_scan|seq_tup_read|idx_scan|idx_tup_(?:read|fetch)"
    r"|(?:auto)?(?:vacuum|analyze)_count|checkpoints_(?:timed|req)|checkpoint_(?:write|sync)_time"
    r"|buffers_(?:checkpoint|clean|backend|backend_fsync|alloc)|maxwritten_clean|blk_(?:read|write)_time"
    r"|calls|total_time|self_time|n_calls|n_returned_rows|n_tuples_(?:fetched|returned|inserted|updated|deleted)"
    r"|n_blocks_(?:fetched|hit)|n_(?:soft|hard)_parse|total_elapse_time|db_time|cpu_time|execution_time)$", re.I)

# 起算时刻(v1.7.2 rc7 复审):各族计数从哪个 stats_reset 起算不一样,注记只能写那个视图自己的重置时刻。
#   · 库级(pg_stat_database / 冲突视图的列):起算点是这个库自己那一行的 stats_reset;
#   · 后台写(pg_stat_bgwriter):有自己的 stats_reset,与库级无关;
#   · 其余(语句统计、表和索引统计等):起算点与库级 stats_reset 无关(语句累计值随实例重启清零,表级还能单表重置),
#     起算时刻不明。
DATABASE_COUNTER = re.compile(
    r"^(?:confl_[a-z_]+|conflicts|xact_(?:commit|rollback)|deadlocks|temp_(?:files|bytes)|blks_(?:read|hit)"
    r"|tup_(?:returned|fetched|inserted|updated|deleted)|blk_(?:read|write)_time)$", re.I)
BGWRITER_COUNTER = re.compile(
    r"^(?:checkpoints_(?:timed|req)|checkpoint_(?:write|sync)_time|buffers_(?:checkpoint|clean|backend|backend_fsync|alloc)"
    r"|maxwritten_clean)$", re.I)
SCOPE_DATABASE = "database"
SCOPE_BGWRITER = "bgwriter"


# 同一事件按原因拆开的计数族:各项互斥、相加是同一事件的总次数,分项对比才有「主要是哪个原因」的意思。
# 两处用:证据门的分项闭环(readings.separates)与申请检查的分项对比(propose_check.breakdown_problems)。
# 族清单是数据:要加一族,确认它的各列确是同一事件的不同原因、单位相同、没有天然悬殊的列,再登记在这里。
CAUSE_SPLITS = ("confl_",)        # 查询因回放冲突被取消,按冲突类型拆开


def is_counter(column: str) -> bool:
    return bool(COUNTER.match(str(column or "").strip()))


def reset_scope(column: str) -> str:
    """这列累计计数按哪个 stats_reset 起算:SCOPE_DATABASE / SCOPE_BGWRITER;起算时刻不明(或不是累计计数)时为空串。"""
    name = str(column or "").strip()
    if DATABASE_COUNTER.match(name):
        return SCOPE_DATABASE
    return SCOPE_BGWRITER if BGWRITER_COUNTER.match(name) else ""


def family(column: str) -> str:
    """同一族的前缀(最后一个下划线之前,含下划线):confl_snapshot / confl_lock → confl_。不是累计计数列时为空串。"""
    name = str(column or "").strip().lower()
    if not is_counter(name) or "_" not in name:
        return ""
    return name.rsplit("_", 1)[0] + "_"


def families(columns: Iterable[str]) -> Dict[str, List[str]]:
    """输出列里同一族、至少两项的累计计数:{前缀: [列名…]}(保持原顺序)。"""
    out: Dict[str, List[str]] = {}
    for col in columns:
        fam = family(col)
        if fam and col not in out.get(fam, []):
            out.setdefault(fam, []).append(col)
    return {fam: cols for fam, cols in out.items() if len(cols) >= 2}
