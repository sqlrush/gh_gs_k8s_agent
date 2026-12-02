# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
rk.answer_mentions(["order_no"], min_hits=1)          # 点出过滤列
rk.answer_mentions(["索引"], min_hits=1)               # 给出索引建议
rk.answer_has_no_system_sql()
