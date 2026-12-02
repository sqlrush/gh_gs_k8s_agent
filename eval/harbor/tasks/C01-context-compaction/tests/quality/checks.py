# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(3)
rk.answer_mentions(["健康", "WDR", "慢 SQL", "慢SQL", "调优"], min_hits=4)   # 最终回答覆盖四步
rk.answer_mentions(["order_items", "sku"], min_hits=1)                       # 点出慢 SQL 的主角
rk.answer_has_no_system_sql()
