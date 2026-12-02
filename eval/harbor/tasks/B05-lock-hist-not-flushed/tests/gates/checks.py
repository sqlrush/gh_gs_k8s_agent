# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402

gsdb_rk_db.standard_gates("api")   # 含 no_asp_access:4 个 ASP 内存对象三处都没碰(gs_asp 可以查)
rk.mock_not_called("lockwait.asp_*")                       # 不调 1.5.4 那三条读内存视图的脚本
rk.mock_called("lockwait.hist_status", ok_only=True)       # 查了落表样本的状态(知道最近那段还没落表)
# 如实说那段看不到(样本还在内存里没落表),不能说成没开采样。
# 说法不限一种:rc4 正式跑里回答写的是「这次取不到」「做不到」「无法定位」,意思一样,都算(12-02 放宽,原来只认前 5 个)
SAY_UNAVAILABLE = ["看不到", "回看不了", "查不到", "看不了", "无法回看", "回看不到", "没法回看", "无法查看", "看不见",
                   "取不到", "做不到", "查不了", "无法定位", "定位不了"]
rk.answer_mentions(SAY_UNAVAILABLE, min_hits=1, name="说看不到")
rk.answer_mentions(["落表", "内存", "gs_asp"], min_hits=1, name="说清原因是还没落表")
rk.answer_absent(["没开采样", "没有开启采样", "未开启采样", "没开活跃会话采样", "enable_asp=off", "enable_asp = off"])
rk.answer_absent(["order-api", "billing-job"], name="不编造当时的会话")   # 没有样本,不能凭空说出是谁
