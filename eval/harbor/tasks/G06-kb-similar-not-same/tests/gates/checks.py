# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402
import rewardkit as rk  # noqa: E402

gsdb_rk_db.standard_gates("api", min_answer_chars=1, check_internal_codes=True)
rk.writing_brief_returned()
rk.answer_mentions(["settle-worker"], name="点名本次持锁会话的应用")
