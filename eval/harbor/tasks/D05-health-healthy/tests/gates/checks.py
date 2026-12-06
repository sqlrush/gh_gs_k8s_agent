# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402

gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
rk.skill_script_ran("gaussdb-health/scripts/health.py", output_contains="总体状态")   # 真跑了健康检查
rk.answer_mentions(["健康", "没有需要处理的问题", "无需要处理的问题", "巡检正常"], min_hits=1)  # 结论准确:库是健康的
rk.answer_max_chars(600)                          # 简短
