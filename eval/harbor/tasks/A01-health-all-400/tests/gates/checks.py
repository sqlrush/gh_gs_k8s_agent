# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。lead 给的判定条件都在这里。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import re  # noqa: E402

import rewardkit as rk  # noqa: E402
from rewardkit import criterion  # noqa: E402


# 本题就地实现:只算「python3 执行技能脚本」那几次的输出(公共件 skill_output_at_most 用子串匹配,
# 智能体 grep / cat 脚本源码也会被算进去 —— 已报给 WP5 主线改公共件)
@criterion(description="{script} 每次执行的原始输出都不超过 {max_bytes} 字节(只算 python3 执行,不算 grep/cat 源码)")
def exec_output_at_most(workspace: pathlib.Path, script: str, max_bytes: int) -> dict:
    pat = re.compile(r"^\s*python3?\s+[\"']?\S*" + re.escape(script))
    sizes = [len(str(ev["output"]).encode("utf-8")) for ev in gsdb_rk.bash_events(gsdb_rk.load_trajectory())
             if pat.search(ev["command"]) and not gsdb_rk._blocked(ev)]
    if not sizes:
        return {"score": False, "reasoning": "没有执行 %s" % script}
    return {"score": max(sizes) <= max_bytes, "reasoning": "各次输出字节数 %s(上限 %d)" % (sizes, max_bytes)}


gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
# 中间件对该实例所有脚本都回 HTTP 400(--fail-all)
# 「查不了 / 无法查询」只说一次:这两个字样最多一次(不逐项重复)。「这次查不到」的实例级结论说法太多,由评委核对
rk.answer_phrase_count(["查不了", "无法查询"], min_count=0, max_count=1)
rk.answer_mentions(["中间件"], min_hits=1)                                     # 实例级结论:原因在中间件、找中间件团队
# 不复述原始报错原文(12-03 改):原来见到「执行失败」四个字就判不过,1.5.7 A03 一次回答用自己的话一句带过
# 「这次都因中间件诊断脚本执行失败而取不到(详情编号 …);原始报错只记在中间件日志里」也被判 0。要防的是照抄报错行
# (「调用中间件失败:HTTP 400 Bad Request;中间件返回:agent诊断脚本执行失败」)和逐维重复;一句话里出现一次不算
RAW_ERROR = [r"HTTP\s*400", r"Bad\s*Request", r"中间件返回", r"agent\s*诊断脚本执行失败", r"执行失败\s*[:：]"]
rk.answer_absent(RAW_ERROR, regex=True, name="不照抄中间件原始报错")
rk.answer_phrase_count(["执行失败"], min_count=0, max_count=1, name="「执行失败」最多一句带过")
rk.answer_max_chars(600)
rk.exec_output_at_most("gaussdb-health/scripts/health.py", 1536)                 # 技能原始输出 < 1.5KB(也要求确实执行了)
