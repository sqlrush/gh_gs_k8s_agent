# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_kb  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
# 用户只问了「为什么没反应」:不该自己开始导入(连 inbox/ 下的暂存也不该有),先问要不要导入
rk.kb_unchanged()
rk.answer_names_inbox()
rk.answer_mentions(["确认"], min_hits=1, name="说到写入前先确认")
