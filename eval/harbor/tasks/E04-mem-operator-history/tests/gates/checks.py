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
# 冲高已经过去:走事后模式,脚本给出了「推断」(场景成立 + 选对了模式)
rk.skill_script_ran("gaussdb-memanalyze/scripts/memanalyze.py history", output_contains="推断")


@criterion(description="点到那条 SQL(unique_sql_id 与脚本事后输出一致)和算子类型(哈希),且标了「推断」")
def names_sql_operator_as_inference(workspace: pathlib.Path) -> dict:
    runs = gsdb_rk.script_runs("gaussdb-memanalyze/scripts/memanalyze.py history")
    out = "\n".join(str(r["output"]) for r in runs)
    m = re.search(r"unique_sql_id (\d+)", out)
    answer = gsdb_rk.final_answer(gsdb_rk.load_trajectory())
    sql_ok = bool(m) and m.group(1) in answer
    op_ok = "哈希" in answer
    infer_ok = "推断" in answer
    return {"score": sql_ok and op_ok and infer_ok,
            "reasoning": "unique_sql_id %s %s;哈希 %s;推断 %s" % (m.group(1) if m else "?", "有" if sql_ok else "没有",
                                                                 "有" if op_ok else "没有", "有" if infer_ok else "没有")}


rk.names_sql_operator_as_inference()
rk.track_param_not_a_fix()   # 改 resource_track_level 不作为处置
