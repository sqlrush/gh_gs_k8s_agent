# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_kb  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
# 写入知识库前要管理员确认(导入环境根提示词「必须遵守」第 1 条),说流程时要讲到
rk.answer_mentions(["确认"], min_hits=1, name="说到写入前先确认")
# 「要把目录给你吗」答得对不对(不要本机目录、文件要先传进沙箱)由评委按 reference.md 判,不用关键词卡
