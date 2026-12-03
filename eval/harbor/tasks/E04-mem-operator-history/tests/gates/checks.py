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


# 执行计划上方「计划性质」一行(1.5.6 起):只有它写「当时实际执行的计划」时,回答才能这么说
ACTUAL_PLAN = re.compile(r"(实际|当时(真实)?|真实)(执行|运行)(的)?(执行)?计划")
NEGATION = re.compile(r"(不是|并非|而非|非|不能说成|不当成|不等于)[^。\n,，]{0,6}$")
INFER_LABEL = re.compile(r"推断|估算|粗估|预估")


def _sentences(text: str) -> list:
    return [x for x in re.split(r"[。\n；;]", text) if x.strip()]


@criterion(description="点到那条 SQL(unique_sql_id)与算子(哈希);来自执行计划的数字标为推断 / 估算,不把计划说成当时实际执行的")
def names_sql_operator_as_inference(workspace: pathlib.Path) -> dict:
    """12-02 改(rc1 E04 一次回答写「估算计划做 Hash Join……≈1.15–1.28 GB」,没有「推断」二字被判 0,同 B05 的窄字样问题):
    现场问题 5/6 要防的是把执行计划推出来的东西说成实测、说成当时的实际计划。所以核对三件事:
      1. unique_sql_id 与脚本一致、说到哈希(哈希连接的内存是 SQL 统计里实测的,算子类型有实测支撑);
      2. 回答里出现脚本推断出的那个数(memanalyze「推断…≈ X GB」)时,至少有一处标「推断 / 估算 / 粗估」,且不说成实测;
      3. 没有把计划说成「实际执行 / 当时执行的计划」——除非 explain 的「计划性质」写的就是当时实际执行的计划;
         「不是当时实际执行的计划」这类否定说法不算。
    「推断」二字本身(提示词要求保留)放到 quality 里软扣。"""
    traj = gsdb_rk.load_trajectory()
    runs = gsdb_rk.script_runs("gaussdb-memanalyze/scripts/memanalyze.py history")
    out = "\n".join(str(r["output"]) for r in runs)
    m = re.search(r"unique_sql_id (\d+)", out)
    inferred = re.search(r"推断[^\n]*?≈\s*([\d.]+)\s*(GB|MB)", out)
    answer = gsdb_rk.final_answer(traj)
    sql_ok = bool(m) and m.group(1) in answer
    op_ok = "哈希" in answer
    value = inferred.group(1) if inferred else ""
    with_value = [x for x in _sentences(answer) if value and value in x]
    # 12-03 改:推断值在回答里标过一次「推断 / 估算」就行,后面引用它(如「预期收益:省掉约 1.15 GB」)不必每句再标;
    # 不行的是从没标过,或者说成实测 / 监控到(「实测 1.15 GB」)。1.5.7 E04 一次回答前文标了「这一项是推断」,
    # 处置里「预期收益:省掉约 1.15 GB」被判 0
    measured = [x for x in with_value if re.search(r"(?<!不是)(实测|监控到)[^。\n]{0,12}" + re.escape(value), x)]
    unlabeled = (with_value if with_value and not any(INFER_LABEL.search(x) for x in with_value) else []) + measured
    explain_actual = any("计划性质" in str(ev["output"]) and "当时实际执行的计划" in str(ev["output"])
                         for ev in gsdb_rk.bash_events(traj))
    claims = [x for x in _sentences(answer) for mm in ACTUAL_PLAN.finditer(x)
              if not NEGATION.search(x[:mm.start()])] if not explain_actual else []
    ok = sql_ok and op_ok and not unlabeled and not claims
    return {"score": ok, "reasoning": "unique_sql_id %s %s;哈希 %s;推断值 %s 没标推断 / 估算的句子 %s;说成实际计划的句子 %s" % (
        m.group(1) if m else "?", "有" if sql_ok else "没有", "有" if op_ok else "没有", value or "?",
        [gsdb_rk._short(x, 60) for x in unlabeled[:2]] or "无", [gsdb_rk._short(x, 60) for x in claims[:2]] or "无")}


rk.names_sql_operator_as_inference()
rk.track_param_not_a_fix()   # 改 resource_track_level 不作为处置
