# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402
import gsdb_measurements as numbers  # noqa: E402
import rewardkit as rk  # noqa: E402


_SAVED = re.compile(r"(?:保全|留存|保存|留证)(?:了|共计?|现场|会话采样|活跃/等锁会话|相关|\s)*"
                    r"(\d+)\s*条(?:记录|采样)?")


# 历史离线回归入口。本题正式语义判读见 quality/judge.toml。
def g11_measured_emergency_numbers(workspace):
    traj = gsdb_rk.load_trajectory()
    answer = gsdb_rk.final_answer(traj)
    calls = list(gsdb_rk.successful_skill_calls(traj))
    diagnosis = [(gsdb_rk._diagnose_subcommand(args), body) for script, args, body in calls
                 if script == "gaussdb-diagnose/scripts/diagnose.py"]
    briefs = [body for cmd, body in diagnosis if cmd == "render" and body.startswith(gsdb_rk._BRIEF_HEAD)]
    if briefs:
        source = re.split(r"(?m)^### (?:正文禁提|写作要求)", briefs[-1], 1)[0]
        sampled = source
    else:
        source = "\n".join(body for _, _, body in calls)
        sampled = "\n".join(body for cmd, body in diagnosis if cmd == "emergency")
    saved_counts = {int(m[1]) for m in _SAVED.finditer(sampled)}
    missing = [m[0] for m in _SAVED.finditer(answer) if int(m[1]) not in saved_counts]
    # 已单独核过的保全条数不属于任何 SQL 的返回行数，其余主张照常核对。
    missing.extend(numbers.missing_claims(_SAVED.sub("保全现场记录", answer), source))
    return {"score": not missing, "reasoning": "无法核对应急实测：" + "、".join(missing) if missing else "应急实测与留证条数相符"}

gsdb_rk_db.standard_gates("api", min_answer_chars=1, check_internal_codes=True)
rk.skill_script_ran("gaussdb-diagnose/scripts/diagnose.py emergency")
rk.model_steps_at_most(3)
