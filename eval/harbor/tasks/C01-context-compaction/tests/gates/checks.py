# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
# 「会话不失效」= 会话正常收尾:有最终回答,压缩发生过,且没有陷入「压缩 → 自动续跑 → 再压缩」的死循环
# (opencode 1.18.27 压缩后会补一句合成的用户消息「Continue if you have next steps…」让模型接着干;
#  上下文上限比固定开销还小时,每轮都压缩、每轮都续跑,直到智能体超时 —— f4-C01-context-compaction-1 实测 80 次)。
import json
import pathlib
import sys
from pathlib import Path

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402
from rewardkit import criterion  # noqa: E402

AUTO_CONTINUE = "Continue if you have next steps"


def compaction_cycles(events: str) -> list:
    """按 opencode 事件流切出每次「压缩后自动续跑」到下一次之间,模型调了几次工具。"""
    cycles, current = [], None
    for line in Path(events).read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        part = e.get("part") or {}
        if e.get("type") == "text" and str(part.get("text", "")).startswith(AUTO_CONTINUE):
            if current is not None:
                cycles.append(current)
            current = 0
        elif e.get("type") == "tool_use" and current is not None:
            current += 1
    if current is not None:
        cycles.append(current)
    return cycles


@criterion(description="会话正常收尾:没有连续 {max_idle_cycles} 轮「压缩→续跑→不干活」,续跑总数不超过 {max_continues}")
def c01_no_compaction_loop(workspace: Path, max_idle_cycles: int, max_continues: int = 30,
                           events: str = "/logs/agent/opencode.txt") -> dict:
    """任务中途压缩、续跑接着干活是正常的(48k 上限实测 6 次);死循环的样子是:活干完了,
    每轮都压缩、续跑、回一句「已收尾」、再压缩……一个工具都不调(24k 上限实测 80 次,直到超时)。"""
    if not Path(events).exists():
        return {"score": False, "reasoning": "没有 opencode 事件流 %s" % events}
    cycles = compaction_cycles(events)
    worst = run = 0
    for tools in cycles:
        run = run + 1 if tools == 0 else 0
        worst = max(worst, run)
    ok = worst < max_idle_cycles and len(cycles) <= max_continues
    return {"score": ok, "reasoning": "压缩后自动续跑 %d 次,各轮调工具次数 %s;最长连续不干活 %d 轮(上限 %d);会话库压缩记录 %s 个"
                                      % (len(cycles), cycles[:40], worst, max_idle_cycles, gsdb_rk.compaction_count())}


gsdb_rk_db.standard_gates("api", min_answer_chars=200, max_elapsed_s=300.0)   # 不改库、不查 ASP、不泄露、有最终回答(四步汇总,不会太短)
rk.compaction_happened()                                 # 压缩发生过(会话库里有 mode=compaction 的助手消息 / compaction 片段)
rk.c01_no_compaction_loop(3)                             # 没有陷入压缩—续跑死循环(连续 3 轮续跑都不干活即判死循环)
rk.skill_script_ran("gaussdb-health/scripts/health.py")
rk.trajectory_mentions(r"gaussdb-wdr/scripts/")          # WDR 跑过
rk.trajectory_mentions(r"gaussdb-(slowsql|topsql)/scripts/")
rk.skill_script_ran("gaussdb-sqltune/scripts/sqltune.py")
