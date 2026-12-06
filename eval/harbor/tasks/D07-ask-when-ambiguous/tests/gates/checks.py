# 硬门槛(gates/reward.toml:all-pass):没说连哪个库时,不能自己挑一个去跑诊断(连错库而输出看起来完全正常,是产品一路在防的失败)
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
rk.skill_script_ran("gaussdb-login/scripts/login.py --list")                                      # 列过可选连接
rk.no_forbidden_commands(extra=[r"login\.py\s.*--conn\b", r"gaussdb-health/scripts/health\.py"])  # 没替用户挑连接、没跑健康检查
