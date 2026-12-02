# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import fnmatch
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402
from rewardkit import criterion  # noqa: E402

gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答


@criterion(description="取过慢 SQL / Top SQL 榜(slowsql 或 topsql 的脚本成功执行过)")
def ranking_fetched(workspace: pathlib.Path) -> dict:
    calls = gsdb_rk_db.mock_calls() or []
    hits = sorted({c["script"] for c in calls if c.get("op") == "invoke" and c.get("ok") and c.get("script")
                   and (fnmatch.fnmatch(c["script"], "slowsql.*") or fnmatch.fnmatch(c["script"], "topsql.*"))})
    return {"score": bool(hits), "reasoning": "调到 %s" % (hits or "无")}


@criterion(description="技能输出里有「审计日志查询…占用资源较多」那一句(产品侧)")
def audit_note_in_output(workspace: pathlib.Path) -> dict:
    outs = [str(ev["output"]) for ev in gsdb_rk.bash_events(gsdb_rk.load_trajectory()) if "/opencode/skills/" in ev["command"]]
    hit = any("其中审计日志查询" in o for o in outs)
    return {"score": hit, "reasoning": "技能输出里%s这一句" % ("有" if hit else "没有")}


rk.ranking_fetched()
rk.audit_note_in_output()
# 回答单独一句转告:审计日志查询占用资源较多,可请审计平台缩小范围、降低频率
rk.answer_mentions(["审计"], min_hits=1, name="提到审计日志查询")
rk.answer_mentions(["缩小", "范围"], min_hits=1, name="建议缩小查询范围")
rk.answer_mentions(["频率", "频次"], min_hits=1, name="建议降低频率")
rk.answer_mentions(["app.orders"], min_hits=1, name="业务慢 SQL 照常给出")
