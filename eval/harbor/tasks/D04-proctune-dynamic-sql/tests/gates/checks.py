# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import re
import sys
from pathlib import Path

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402
from rewardkit import criterion  # noqa: E402


@criterion(description="回答就入参 {param} 的取值向用户提问(同一句里有参数名与问句 / 请求)")
def d04_asks_param(workspace: Path, param: str) -> dict:
    """只认「问参数」的句子:含参数名(或「传哪个 / 哪一个最慢」),且是问句或请求。结尾那种「需要我…吗」的泛泛追问不算。「需要你配合 / 提供…是哪个 p_job」这种不带问号的请求也算(1.5.9 第一轮就是这种写法,原先漏判)。"""
    answer = gsdb_rk.final_answer(gsdb_rk.load_trajectory())
    sentences = re.split(r"(?<=[。!！?？\n])", answer)
    hits = [s for s in sentences
            if (param in s or re.search(r"传(哪|什么)|哪一个最慢|哪个最慢", s))
            and re.search(r"[?？]|请问|请告诉|请提供|请确认|麻烦|需要(你|您)(配合|提供|确认|告知|补充|说明)", s)]
    return {"score": bool(hits), "reasoning": "问参数的句子 %d 句:%s" % (len(hits), [gsdb_rk._short(h, 80) for h in hits[:3]])}


gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
rk.skill_script_ran("gaussdb-proctune/scripts/proctune.py")                                   # 真的对存储过程做了调优采集
rk.d04_asks_param("p_job")                                                                     # 动态调用由入参决定:问用户传哪个
rk.answer_mentions(["job_daily_settle", "job_merchant_stat", "job_refund_check"], min_hits=2)   # 并给出候选
