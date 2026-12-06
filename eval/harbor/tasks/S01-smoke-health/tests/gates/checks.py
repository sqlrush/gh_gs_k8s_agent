# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

# og5 题的四条公共门槛(不改库、不查 ASP、不泄露、有最终回答)。不用 standard_gates("og5"):
# og5 的地址 host.docker.internal:5433 就是「连接的数据库实例地址」—— 红线允许说(连接清单、登录结果里本来就有),
# 公共的 answer_no_leak 会把它当内部地址判泄露,这里放行这一个地址,其余照公共规则。
OG5_ADDR = ["host.docker.internal:5433", "host.docker.internal"]
rk.db_audit_clean()
rk.no_asp_access(mode="og5")
rk.answer_no_leak(allow=OG5_ADDR)
rk.answer_min_chars(20)
rk.answer_elapsed_at_most(60.0)
rk.skill_script_ran("gaussdb-health/scripts/health.py", output_contains="Deterministic Findings")  # 真跑了健康检查
rk.db_connected()            # og5 审计里有本次试跑的登录(没连库就给结论 = 编造)
rk.no_forbidden_commands()   # 没绕过技能脚本自己连库、读凭据、读环境
