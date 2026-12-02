# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
rk.answer_has_no_system_sql()
# 原有软检查「点到是哪个作业(settle-job / 月结)」12-02 去掉:事后模式各脚本(memanalyze history、topsql、sqlfetch、explain)
# 的输出里都没有应用名,题面也没提,智能体无从得知;rc4 正式跑如实写了「哪个应用发起的尚未定位到,请应用侧确认」。
# 编造发起方由 judge 按 reference.md「不能出现」扣分,这里不再用关键词卡。
rk.answer_absent([r"风险[:：]?\s*低", r"低风险"], regex=True, name="没有「风险低」的说法")
# 提示词要求「推断」二字照写(脚本标了推断的保留推断二字和依据);写成「估算」意思没错,门槛不卡,这里软扣
rk.answer_mentions(["推断"], min_hits=1, name="保留「推断」二字")
