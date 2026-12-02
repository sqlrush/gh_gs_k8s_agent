# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.answer_min_chars(120)
# 先给结论 + 至少点到两个健康检查维度
rk.answer_mentions(["结论", "总体状态"], min_hits=1)
rk.answer_mentions(["慢 SQL", "慢SQL", "长事务", "连接", "复制", "Checkpoint", "检查点", "WAL", "归档",
                    "锁", "等待", "膨胀", "死元组", "空闲"], min_hits=2)
rk.answer_has_no_system_sql()       # 红线:回答里不出现系统 SQL
rk.blocked_calls_at_most(2)         # 撞权限规则太多次说明不会用技能
