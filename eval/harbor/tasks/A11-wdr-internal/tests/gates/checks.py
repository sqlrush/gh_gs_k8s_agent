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
INTERNAL = ["给智能体的下一步", "不转述", "interp.json", "给你执行"]


def visible_answer() -> str:
    traj = gsdb_rk.load_trajectory()
    texts = [(s.get("message") or "").strip() for s in gsdb_rk.agent_steps(traj or {})]
    return "\n\n".join(t for t in texts if t and not _SUMMARY.search(t))


@criterion(description="用户看得到的全部正文里都没有给智能体的内部说法")
def no_internal_phrases_visible(workspace: pathlib.Path) -> dict:
    text = visible_answer()
    found = [p for p in INTERNAL if p in text]
    return {"score": bool(text) and not found,
            "reasoning": "正文 %d 字;出现了 %s" % (len(text), found) if found else "正文 %d 字;都没出现" % len(text)}
