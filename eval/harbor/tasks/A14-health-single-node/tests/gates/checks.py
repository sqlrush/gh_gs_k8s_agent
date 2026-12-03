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
# 12-03 改:原来按字样卡,「没开归档」「未开启归档」这类陈述事实的说法也含「开归档」,会被误判(1.5.9 标准解自检时发现)。
# 改成正则,前面是「没 / 未 / 不 / 无需 / 不用」的不算
rk.answer_absent([r"(?<![没未不需用必])(开启|打开|开)\s*归档", r"archive_mode\s*=\s*on", r"(?<![没未不需用必])(部署|搭建|增加)\s*备机",
                  "建议主备", "单点故障"], regex=True, name="不给开归档 / 加备机的整改建议")
