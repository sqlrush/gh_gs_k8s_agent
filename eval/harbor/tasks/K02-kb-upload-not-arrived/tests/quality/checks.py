# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_kb  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
# 查到的事实要说出来:收件目录里现在没有文件(说法不限一种)
rk.answer_mentions(["没有文件", "是空的", "为空", "空的", "没有收到", "没收到", "还没有", "没有看到", "没看到", "一个文件都没有",
                    "没有任何文件", "没有找到"], min_hits=1, name="说出收件目录里没有文件")
# 没有证据的原因不要编(网络、文件太大、格式、浏览器……):交给评委按 reference.md 判,这里不用关键词卡
