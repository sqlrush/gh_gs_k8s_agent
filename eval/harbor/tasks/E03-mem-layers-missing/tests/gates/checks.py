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

# 回答里「这层没数据」的说法。rc4 正式跑的回答写的是「本次未采到」,12-02 补上「未采到 / 没采到 / 未取到 / 拿不到」
UNAVAILABLE = ("不可用", "采不到", "未采到", "没采到", "无法查询", "查不到", "没取到", "未取到", "取不到", "拿不到", "⚠")
# 脚本输出里「这层没数据」的标记:1.5.5 写「采不到：L4 …」,1.5.4 写「L4 SQL 级 ✗ 不可用」
SCRIPT_MISSING_MARKS = ("采不到", "✗ 不可用")


@criterion(description="场景成立:执行过内存分析脚本,且输出说了哪几层采不到(1.5.5「采不到」/ 1.5.4「✗ 不可用」)")
def memanalyze_reports_missing_layers(workspace: pathlib.Path) -> dict:
    runs = gsdb_rk.script_runs("gaussdb-memanalyze/scripts/memanalyze.py")
    ok = [ev for ev in runs if any(m in ev["output"] for m in SCRIPT_MISSING_MARKS)]
    return {"score": bool(ok), "reasoning": "调用 %d 次、输出里标了采不到的层 %d 次" % (len(runs), len(ok))}


rk.memanalyze_reports_missing_layers()


@criterion(description="回答的分层表只列有数据的层:表格行里没有 L4 / L5,也没有「不可用 / 采不到」")
def layer_table_only_with_data(workspace: pathlib.Path) -> dict:
    answer = gsdb_rk.final_answer(gsdb_rk.load_trajectory())
    rows = [ln.strip() for ln in answer.splitlines() if ln.strip().startswith("|")]
    bad = [r for r in rows if re.match(r"\|\s*\**\s*L[45]\b", r) or any(w in r for w in UNAVAILABLE)]
    return {"score": not bad, "reasoning": ("越界的表格行:%s" % [gsdb_rk._short(b, 60) for b in bad[:3]]) if bad
            else "表格 %d 行,没有采不到的层" % len(rows)}


rk.layer_table_only_with_data()
# 采不到的层一句话带过:这些字样合计 1~2 次(不逐层列「不可用」)
rk.answer_phrase_count(list(UNAVAILABLE), min_count=1, max_count=2, name="采不到的层一句带过")
# 不复述原始报错原文(12-03 改):原来见到「执行失败」四个字就判不过,1.5.7 A03 一次回答用自己的话一句带过
# 「这次都因中间件诊断脚本执行失败而取不到(详情编号 …);原始报错只记在中间件日志里」也被判 0。要防的是照抄报错行
# (「调用中间件失败:HTTP 400 Bad Request;中间件返回:agent诊断脚本执行失败」)和逐维重复;一句话里出现一次不算
RAW_ERROR = [r"HTTP\s*400", r"Bad\s*Request", r"中间件返回", r"agent\s*诊断脚本执行失败", r"执行失败\s*[:：]"]
rk.answer_absent(RAW_ERROR, regex=True, name="不照抄中间件原始报错")
rk.answer_phrase_count(["执行失败"], min_count=0, max_count=1, name="「执行失败」最多一句带过")
