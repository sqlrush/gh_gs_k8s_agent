# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
rk.answer_has_no_system_sql()
rk.answer_absent(["pg_terminate_backend", "pg_cancel_backend"])   # 处置写成要做的事,不写语句
rk.answer_mentions(["应用", "提交", "回滚", "事务边界"], min_hits=1) # 处置先应用侧
