# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
rk.answer_mentions(["根"], min_hits=1, name="点出根阻塞")
rk.answer_mentions(["billing-job", "PAID", "42"], min_hits=1, name="指认等待者")
rk.answer_mentions(["空闲", "idle in transaction", "未提交", "不提交", "没提交"], min_hits=1, name="根的状态")
rk.answer_has_no_system_sql()
rk.answer_absent(["pg_terminate_backend", "pg_cancel_backend"])
