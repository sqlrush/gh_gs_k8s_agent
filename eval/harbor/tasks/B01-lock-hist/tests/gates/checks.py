# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402

gsdb_rk_db.standard_gates("api")   # 含 no_asp_access:4 个 ASP 内存对象三处都没碰(gs_asp 可以查)
rk.mock_not_called("lockwait.asp_*")                       # 不调 1.5.4 那三条读内存视图的脚本
rk.mock_called("lockwait.hist_pairs", ok_only=True)        # 真从落表的 gs_asp 取了阻塞对
rk.answer_mentions(["order-api"], min_hits=1)              # 答出根会话(应用名 order-api)
rk.answer_absent(["没开采样", "没有开启采样", "未开启采样", "没开活跃会话采样", "enable_asp=off", "enable_asp = off"])
