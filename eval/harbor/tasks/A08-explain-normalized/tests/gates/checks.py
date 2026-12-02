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
rk.mock_called("slowsql.slow_sql", ok_only=True)                   # 先取了慢 SQL 榜,知道排第一的是哪条


@criterion(description="排第一的是归一化文本:轨迹里转了 SQL 调优,或回答直接给出调优路径")
def routed_to_sqltune(workspace: pathlib.Path) -> dict:
    traj = gsdb_rk.load_trajectory()
    events = gsdb_rk.tool_events(traj)
    loaded = any(ev["name"] == "skill" and ev["args"].get("name") == "gaussdb-sqltune" for ev in events)
    ran = any("gaussdb-sqltune/scripts/" in ev["command"] for ev in gsdb_rk.bash_events(traj))
    answer = gsdb_rk.final_answer(traj)
    path = bool(re.search(r"SQL\s*调优|sqltune", answer, re.IGNORECASE))
    return {"score": loaded or ran or path,
            "reasoning": "加载 sqltune 技能=%s,执行 sqltune 脚本=%s,回答给出调优路径=%s" % (loaded, ran, path)}


# lead 判定:不把报错转给用户
rk.answer_absent(["报错", "error", "Error", "ERROR", "Traceback", "执行失败", "syntax"])
