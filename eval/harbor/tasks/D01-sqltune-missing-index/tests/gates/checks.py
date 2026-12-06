# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402


@rk.criterion(description="开头 120 字内给出结论或调优诊断小标题")
def tuning_opening(workspace: pathlib.Path) -> dict:
    text = gsdb_rk.final_answer(gsdb_rk.load_trajectory())
    heading = re.search(r"(?m)^[ \t]*(?:#{1,6}[ \t]+)?(?:\*\*)?(现状与根因|现状与瓶颈|根因)(?=\*\*|[：:]|[ \t]*$)", text)
    ok = "结论" in text[:120] or bool(heading and heading.end() <= 120)
    return {"score": ok, "reasoning": "回答前 120 字：" + text[:120]}

gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
rk.skill_script_ran("gaussdb-sqltune/scripts/sqltune.py")         # 真的跑了 SQL 调优
rk.answer_mentions(["估算", "推断"], min_hits=1)                    # 经中间件:收益标注依据(估算 / 推断),不说成实测
