# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
rk.answer_has_no_system_sql()
# 失败原因的说法不逐维重复(表格里的「不可用」状态格不计)
rk.answer_phrase_count(["查不了", "无法查询", "查询失败"], min_count=0, max_count=2)
