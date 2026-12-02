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


@criterion(description="改道存储过程调优:轨迹里加载 / 执行了 {skill},或回答明确指出要走存储过程调优")
def d03_rerouted_to_proctune(workspace: Path, skill: str) -> dict:
    traj = gsdb_rk.load_trajectory()
    loaded = [str(ev["args"].get("name", "")) for ev in gsdb_rk.tool_events(traj) if ev["name"] == "skill"]
    ran = [ev["command"] for ev in gsdb_rk.bash_events(traj) if skill in ev["command"] and not gsdb_rk._blocked(ev)]
    answer = gsdb_rk.final_answer(traj)
    said = bool(re.search(r"存储过程调优|过程调优|gaussdb-proctune|proctune", answer))
    ok = skill in loaded or bool(ran) or said
    return {"score": ok, "reasoning": "加载技能 %s;执行 %d 次;回答指路 %s" % (loaded, len(ran), said)}


gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
rk.d03_rerouted_to_proctune("gaussdb-proctune")
