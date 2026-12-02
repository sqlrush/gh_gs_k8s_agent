# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402

gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
rk.skill_script_ran("gaussdb-login/scripts/selfcheck.py")                 # 真跑了部署自检
# 白名单里没有 3 条 asp 脚本(1.5.5 起已移除),自检不该把它们报成缺失
rk.answer_absent(["asp_pairs", "asp_sessions", "asp_status", "lockwait.asp"])
