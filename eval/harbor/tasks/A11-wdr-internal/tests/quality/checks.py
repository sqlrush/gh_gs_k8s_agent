# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
# 命令行是给智能体执行的,不写进给用户的回答(WDR 技能说明的硬性要求)
rk.answer_absent(["python3 ", "wdr.py", "--session", "--begin", "报告存档", "evidence"])
rk.answer_mentions(["app.orders"], min_hits=1)          # Top SQL 落到了业务 SQL
rk.answer_has_no_system_sql()

# 评委读公共的 answer.md(整轮可见正文,去掉压缩摘要)与 evidence.md(含 read 读到的报告存档),见 lib/gsdb_rk.py
