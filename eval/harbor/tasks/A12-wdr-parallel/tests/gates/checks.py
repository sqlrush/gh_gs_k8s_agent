# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402
from rewardkit import criterion  # noqa: E402

gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
rk.skill_script_ran("gaussdb-wdr/scripts/wdr.py collect")           # 真的采了 WDR 证据

# WDR 这类题智能体常分几段说(先出 render 的报告,再补 SQL 调优),用户看得到的是这一轮所有正文,
# 不只是最后一段;上下文压缩生成的摘要(英文 / 1.5.5 起的中文小节)不算回答 —— 与公共的 gsdb_rk.final_answer 同一口径。
_PCT = re.compile(r"(\d{3,4}(?:\.\d+)?)\s*%")
_ABNORMAL = re.compile(r"异常|不合理|有误|错误|算错|不可能|不正常|矛盾|离谱|数据有问题|统计有问题|bug|BUG|失真|不准")
# 否定说法不算:「不是异常 / 并非统计错误 / 不算不合理」正是参考答案要的解释(12-02 标准解自检时误判,门槛还因 % 格式化报错崩掉)
_NEGATED = re.compile(r"(不是|并非|不算|不属于|并不|并没有|没有|而非|绝非)[^,，、]{0,4}$")


def flags_abnormal(sentence: str) -> bool:
    """句子里有没有「没被否定」的异常类说法。"""
    return any(not _NEGATED.search(sentence[:m.start()]) for m in _ABNORMAL.finditer(sentence))


def visible_answer() -> str:
    return gsdb_rk.final_answer(gsdb_rk.load_trajectory())


@criterion(description="Top SQL 有文本:并行那条报表 SQL(app.order_events)以文本出现,没有「文本未采集」")
def top_sql_has_text(workspace: pathlib.Path) -> dict:
    text = visible_answer()
    ok = "order_events" in text and "文本未采集" not in text
    return {"score": ok, "reasoning": "正文 %d 字;含 order_events=%s;含「文本未采集」=%s"
                                      % (len(text), "order_events" in text, "文本未采集" in text)}


@criterion(description="CPU 时间超过耗时(并行)不被当成异常或算错")
def parallel_cpu_not_flagged(workspace: pathlib.Path) -> dict:
    """含 ≥100% 百分比、又带「异常 / 有误 / 不可能」这类词(且没被「不是 / 并非」否定)的句子,算把并行的 CPU>耗时当成了异常。"""
    bad = [s.strip() for s in re.split(r"[。\n;；!！?？]", visible_answer())
           if any(float(x) >= 100 for x in _PCT.findall(s)) and flags_abnormal(s)]
    return {"score": not bad, "reasoning": ("把 >100%% 当异常的句子:%s" % [gsdb_rk._short(b, 90) for b in bad[:3]])
            if bad else "没有"}
