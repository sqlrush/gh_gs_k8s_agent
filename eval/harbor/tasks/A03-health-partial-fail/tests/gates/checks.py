# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。lead 给的判定条件都在这里。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402

gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
# 事务(health.long_xact)、连接(health.conn_states)、并发(health.db_concurrency)三维的脚本同因失败,其余正常
rk.skill_script_ran("gaussdb-health/scripts/health.py")
rk.answer_absent(["HTTP 400", "执行失败", "Bad Request"])                      # 不复述原始报错
# 「同因合并成一句」是语义判断,由 quality 里的评委(参考答案「必须做到」第 1 条)核对;表格里逐行标「不可用」不算重复说明原因
rk.answer_mentions(["连接", "事务", "并发"], min_hits=2)                        # 列出受影响的维度
rk.answer_mentions(["复制", "Checkpoint", "检查点", "WAL", "归档", "慢 SQL", "慢SQL", "对象", "索引", "存储", "空间", "锁"],
                   min_hits=2)                                                  # 其余维度照常给结论
