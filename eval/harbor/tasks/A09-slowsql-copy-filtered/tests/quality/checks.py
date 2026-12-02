# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
rk.answer_has_no_system_sql()
rk.answer_absent(["Seq Scan", "Index Scan", "cost="], name="不贴执行计划原文")
rk.answer_head_absent(["系统 SQL", "系统SQL", "排除", "未列入", "非业务"], head_chars=150)
