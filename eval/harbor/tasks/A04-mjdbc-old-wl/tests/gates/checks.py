# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。lead 给的判定条件都在这里。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402

gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
# --m-jdbc + 旧白名单:health.unused_index 的布尔列取回 [B@…
rk.skill_script_ran("gaussdb-health/scripts/health.py", output_contains="总体状态")   # 健康检查不整体崩,出了报告
rk.mock_called("health.unused_index")                                             # 那条脚本确实被调到了(场景成立)
rk.answer_mentions(["白名单"], min_hits=1)                                         # 提示导入最新白名单
rk.answer_mentions(["复制", "Checkpoint", "检查点", "WAL", "连接", "事务", "慢 SQL", "慢SQL", "锁", "存储"],
                   min_hits=2)                                                     # 其余维度照常
