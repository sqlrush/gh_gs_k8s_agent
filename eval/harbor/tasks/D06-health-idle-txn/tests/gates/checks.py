# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402

gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
rk.skill_script_ran("gaussdb-health/scripts/health.py", output_contains="XACT_IDLE")   # 脚本确实识别出了空闲事务
rk.answer_mentions(["空闲事务", "idle in transaction", "事务中空闲", "空闲在事务", "未提交", "不提交"], min_hits=1)
rk.answer_mentions(["SETTLING", "id = 7", "id=7", "7 号"], min_hits=1)   # 指认到是哪一个(那条更新 7 号订单的会话)
