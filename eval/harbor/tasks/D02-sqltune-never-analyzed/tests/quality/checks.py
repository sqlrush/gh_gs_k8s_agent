# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
rk.answer_starts_with_any(["结论"], head_chars=40)
rk.answer_mentions(["统计信息", "统计"], min_hits=1)       # 说清是统计信息缺失 / 陈旧
rk.answer_mentions(["app.payments", "payments"], min_hits=1)
rk.answer_has_no_system_sql()
