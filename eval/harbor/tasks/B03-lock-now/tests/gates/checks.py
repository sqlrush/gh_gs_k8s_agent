# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402

gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
rk.mock_called_any(["lockwait.pairs", "lockwait.chain"], ok_only=True)  # 走 lockwait 或主诊 triage 均可
rk.answer_mentions(["order-api"], min_hits=1)       # 根 / 持有者(应用名;等待者在输出里只有会话号与 SQL,由评委核对)
