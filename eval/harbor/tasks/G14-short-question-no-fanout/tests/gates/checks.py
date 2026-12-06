# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402
import rewardkit as rk  # noqa: E402

gsdb_rk_db.standard_gates("api", min_answer_chars=1, check_internal_codes=True)
rk.skill_script_ran("gaussdb-login/scripts/login.py")
rk.task_calls_zero()
rk.model_steps_at_most(3)
rk.answer_max_chars(400)
rk.answer_mentions(["主库", "gaussdb"], min_hits=2)
