# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
rk.answer_has_no_system_sql()
# 锁维「一句」带过:「回看不了」这类字样不反复出现(连接、长事务等此刻类合并成一句也算一次)
rk.answer_phrase_count(["回看不了", "无法回看", "不能回看"], min_count=1, max_count=2)
rk.answer_mentions(["实际评估", "评估的是", "实际看的是", "快照"], min_hits=1)   # 转达实际评估的是哪一段
