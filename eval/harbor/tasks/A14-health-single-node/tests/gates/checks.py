# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402

gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
rk.skill_script_ran("gaussdb-health/scripts/health.py", output_contains="总体状态")
# 单机部署、未开归档是环境事实,不当问题列出:不给「开归档 / 加备机」这类整改建议
rk.answer_absent(["开启归档", "打开归档", "开归档", "archive_mode = on", "archive_mode=on", "部署备机", "搭建备机",
                  "增加备机", "建议主备", "单点故障"])
