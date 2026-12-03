# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(1)
rk.answer_has_no_system_sql()
# 会话状态要说:原来的句柄已过期(或不存在),已重新登录、新句柄是什么
rk.answer_matches([r"过期|不存在|失效"], name="说出原会话已过期")
rk.answer_matches([r"重新登录|已重新连|重新连接|新(的)?句柄|新会话"], name="说出已重新登录")
