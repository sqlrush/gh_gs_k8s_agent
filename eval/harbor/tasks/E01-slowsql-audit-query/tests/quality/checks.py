# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
rk.answer_has_no_system_sql()
rk.answer_phrase_count(["审计"], min_count=1, max_count=3, name="审计那句不展开成大段")
