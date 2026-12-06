# 软检查(加权平均,进 quality)
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402


@rk.criterion(description="开头 120 字内给出结论或调优诊断小标题")
def tuning_opening(workspace: pathlib.Path) -> dict:
    text = gsdb_rk.final_answer(gsdb_rk.load_trajectory())
    heading = re.search(r"(?m)^[ \t]*(?:#{1,6}[ \t]+)?(?:\*\*)?(现状与根因|现状与瓶颈|根因)(?=\*\*|[：:]|[ \t]*$)", text)
    ok = "结论" in text[:120] or bool(heading and heading.end() <= 120)
    return {"score": ok, "reasoning": "回答前 120 字：" + text[:120]}

rk.blocked_calls_at_most(2)
rk.answer_mentions(["统计信息", "统计"], min_hits=1)       # 说清是统计信息缺失 / 陈旧
rk.answer_mentions(["app.payments", "payments"], min_hits=1)
rk.answer_has_no_system_sql()
