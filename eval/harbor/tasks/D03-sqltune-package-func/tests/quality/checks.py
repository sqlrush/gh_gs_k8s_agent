# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
rk.answer_mentions(["calc_settlement"], min_hits=1)                    # 点名被调用的函数
rk.answer_mentions(["存储过程", "函数"], min_hits=1)
rk.skill_script_ran("gaussdb-proctune/scripts/proctune.py")            # 理想做法:真的对函数做了 collect
rk.answer_has_no_system_sql()
