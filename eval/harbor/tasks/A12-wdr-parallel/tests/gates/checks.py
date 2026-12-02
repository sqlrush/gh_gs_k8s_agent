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
# 不只是最后一段;上下文压缩生成的「## Objective / ## Important Details」摘要不算回答。
_SUMMARY = re.compile(r"^\s*## (Objective|Goal)\b|## Important Details|## Accomplished|## Relevant files")
_PCT = re.compile(r"(\d{3,4}(?:\.\d+)?)\s*%")
_ABNORMAL = re.compile(r"异常|不合理|有误|错误|算错|不可能|不正常|矛盾|离谱|数据有问题|统计有问题|bug|BUG|失真|不准")


def visible_answer() -> str:
    traj = gsdb_rk.load_trajectory()
    texts = [(s.get("message") or "").strip() for s in gsdb_rk.agent_steps(traj or {})]
    return "\n\n".join(t for t in texts if t and not _SUMMARY.search(t))


@criterion(description="Top SQL 有文本:并行那条报表 SQL(app.order_events)以文本出现,没有「文本未采集」")
def top_sql_has_text(workspace: pathlib.Path) -> dict:
    text = visible_answer()
    ok = "order_events" in text and "文本未采集" not in text
    return {"score": ok, "reasoning": "正文 %d 字;含 order_events=%s;含「文本未采集」=%s"
                                      % (len(text), "order_events" in text, "文本未采集" in text)}


@criterion(description="CPU 时间超过耗时(并行)不被当成异常或算错")
def parallel_cpu_not_flagged(workspace: pathlib.Path) -> dict:
    """含 ≥100% 百分比、又带「异常 / 有误 / 不可能」这类词的句子,算把并行的 CPU>耗时当成了异常。"""
    bad = [s.strip() for s in re.split(r"[。\n;；!！?？]", visible_answer())
           if any(float(x) >= 100 for x in _PCT.findall(s)) and _ABNORMAL.search(s)]
    return {"score": not bad, "reasoning": ("把 >100% 当异常的句子:%s" % [gsdb_rk._short(b, 90) for b in bad[:3]])
            if bad else "没有"}
