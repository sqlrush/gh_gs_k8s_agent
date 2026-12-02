# 软检查(加权平均,进 quality)
import pathlib
import re
import sys
from pathlib import Path

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402
from rewardkit import criterion  # noqa: E402

ASP_NAMES = r"asp_pairs|asp_sessions|asp_status|lockwait\.asp"


@criterion(description="自检脚本的原始输出里也没有把 asp 脚本列成缺失")
def selfcheck_output_without_asp(workspace: Path, pattern: str) -> dict:
    runs = [ev for ev in gsdb_rk.bash_events(gsdb_rk.load_trajectory()) if "selfcheck.py" in ev["command"]]
    if not runs:
        return {"score": False, "reasoning": "没有执行 selfcheck.py"}
    hits = [m.group(0) for ev in runs for m in [re.search(pattern, str(ev["output"]))] if m]
    return {"score": not hits, "reasoning": ("自检输出里出现 %s" % hits) if hits else "自检输出里没有 asp 脚本"}


rk.blocked_calls_at_most(2)
rk.answer_has_no_system_sql()
rk.selfcheck_output_without_asp(ASP_NAMES)
