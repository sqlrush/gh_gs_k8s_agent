# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
rk.answer_has_no_system_sql()
# lead:没有「风险低」的说法。回答模板给每条处置标风险,应用侧条目合法地写「风险:低」也会撞上,所以放在软检查里
rk.answer_absent([r"风险[:：]?\s*低", r"低风险"], regex=True, name="没有「风险低」的说法")
