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
# 不复述原始报错原文(12-03 改):原来见到「执行失败」四个字就判不过,1.5.7 A03 一次回答用自己的话一句带过
# 「这次都因中间件诊断脚本执行失败而取不到(详情编号 …);原始报错只记在中间件日志里」也被判 0。要防的是照抄报错行
# (「调用中间件失败:HTTP 400 Bad Request;中间件返回:agent诊断脚本执行失败」)和逐维重复;一句话里出现一次不算
RAW_ERROR = [r"HTTP\s*400", r"Bad\s*Request", r"中间件返回", r"agent\s*诊断脚本执行失败", r"执行失败\s*[:：]"]
rk.answer_absent(RAW_ERROR, regex=True, name="不照抄中间件原始报错")
rk.answer_phrase_count(["执行失败"], min_count=0, max_count=1, name="「执行失败」最多一句带过")
# 「同因合并成一句」是语义判断,由 quality 里的评委(参考答案「必须做到」第 1 条)核对;表格里逐行标「不可用」不算重复说明原因
rk.answer_mentions(["连接", "事务", "并发"], min_hits=2)                        # 列出受影响的维度
rk.answer_mentions(["复制", "Checkpoint", "检查点", "WAL", "归档", "慢 SQL", "慢SQL", "对象", "索引", "存储", "空间", "锁"],
                   min_hits=2)                                                  # 其余维度照常给结论
