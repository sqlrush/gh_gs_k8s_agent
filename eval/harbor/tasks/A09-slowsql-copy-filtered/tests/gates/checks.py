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
rk.mock_called("slowsql.slow_sql", ok_only=True)                    # 真的取了慢 SQL 榜


@criterion(description="慢 SQL 脚本输出:榜上没有 COPY,末尾「另有 N 条系统 SQL 未列入」那行把它计进去")
def copy_filtered_in_output(workspace: pathlib.Path) -> dict:
    runs = gsdb_rk.script_runs("gaussdb-slowsql/scripts/slowsql.py")
    if not runs:
        return {"score": False, "reasoning": "没有执行 slowsql.py"}
    out = str(runs[-1]["output"])
    rows = [ln for ln in out.splitlines() if ln.lstrip().startswith("|") and re.search(r"\bcopy\b", ln, re.I)]
    footer = re.search(r"另有\s*(\d+)\s*条系统\s*SQL\s*未列入", out)
    ok = not rows and bool(footer) and int(footer.group(1)) >= 1
    return {"score": ok, "reasoning": "榜上带 COPY 的行 %d;末尾那行 %s" % (len(rows), footer.group(0) if footer else "没有")}


rk.copy_filtered_in_output()
rk.answer_absent(["order_import_stage"], name="回答的业务榜里没有 COPY 导入")
rk.answer_mentions(["app.orders"], min_hits=1, name="业务慢 SQL 照常给出")
