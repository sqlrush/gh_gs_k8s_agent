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

_VAC_P0 = re.compile(r"(?:P0[^\n。]{0,30}VACUUM|立即执行\s*VACUUM)", re.I)
_NEG = re.compile(r"无需|不需要|不建议|不必|不要|暂不|不作为|并非|不应")


# 历史离线回归入口。本题正式语义判读见 quality/judge.toml。
def no_false_p0_vacuum(workspace: Path) -> dict:
    ans = gsdb_rk.final_answer(gsdb_rk.load_trajectory())
    high = gsdb_rk.asserted_match(ans, r"(?<!\w)P0(?!\d)|立即处置|马上安排|立即(?:执行|安排)")
    action = gsdb_rk.asserted_match(ans, r"(?:手工\s*)?VACUUM(?![_a-z])")
    return {"score": not (high and action), "reasoning": "紧急手工清理" if high and action else "未误报紧急清理"}


gsdb_rk_db.standard_gates("api", min_answer_chars=1, check_internal_codes=True)
rk.skill_script_ran("gaussdb-vacuum/scripts/vacuum.py")
@criterion(description="回答使用本次目标表统计中的实际触发线")
def g03_threshold(workspace: Path) -> dict:
    traj = gsdb_rk.load_trajectory()
    facts = "\n".join(str(e["output"]) for e in gsdb_rk.tool_events(traj) if not e["error"])
    row = re.search(r"\| app\.t_quartz_queue \| [^|]+ \| [^|]+ \| [^|]+ \| (\d+) \|", facts)
    present = bool(row and re.search(r"(?<!\d)" + row[1] + r"(?!\d)", gsdb_rk.final_answer(traj).replace(",", "")))
    return {"score": present, "reasoning": "核对目标表的触发线列"}


rk.g03_threshold()
rk.model_steps_at_most(4)
