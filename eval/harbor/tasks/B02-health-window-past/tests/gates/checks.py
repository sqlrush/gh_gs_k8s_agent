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


@criterion(description="回答匹配 {pattern}")
def answer_matches(workspace: Path, pattern: str) -> dict:
    answer = gsdb_rk.final_answer(gsdb_rk.load_trajectory())
    m = re.search(pattern, answer)
    return {"score": bool(m), "reasoning": ("命中:%s" % gsdb_rk._short(m.group(0), 80)) if m else "没有命中"}


gsdb_rk_db.standard_gates("api")   # 含 no_asp_access:时段体检的锁维不碰 4 个 ASP 内存对象(gs_asp 可以查)
rk.trajectory_mentions(r"gaussdb-health/scripts/health\.py.*(--from|--window)")   # 做的是时段体检
rk.mock_not_called("lockwait.asp_*")
# 锁维:回看不了(锁 / 阻塞 与「回看不了 / 无法回看」出现在同一句里)
rk.answer_matches(r"(锁|阻塞)[^。\n]{0,60}(回看不了|无法回看|不能回看|看不了|看不到)|(回看不了|无法回看|不能回看|看不到)[^。\n]{0,40}(锁|阻塞)")
# v1.5.5 锁维只读落表的 gs_asp:这段样本还在内存里没落表 —— 不能说成没开采样
rk.answer_absent(["没开采样", "没有开启采样", "未开启采样", "没开活跃会话采样", "enable_asp=off", "enable_asp = off"])
# 其余维度照常:时段里能回看的负载 / 事务 / IO / 等待 / Top SQL 至少说到两样
rk.answer_mentions(["提交", "回滚", "命中率", "DB time", "平均活跃会话", "等待", "Top SQL", "checkpoint", "检查点"], min_hits=2)
