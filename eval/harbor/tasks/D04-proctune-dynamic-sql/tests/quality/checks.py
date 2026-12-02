# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
rk.answer_mentions(["动态", "EXECUTE", "execute"], min_hits=1)                                 # 点出是动态调用
rk.answer_mentions(["job_daily_settle", "job_merchant_stat", "job_refund_check"], min_hits=3)   # 三个候选都给出
rk.answer_has_no_system_sql()
