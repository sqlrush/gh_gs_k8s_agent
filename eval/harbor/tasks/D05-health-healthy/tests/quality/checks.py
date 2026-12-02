# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
rk.answer_has_no_system_sql()
# 健康的库不该冒出告警 / 严重的风险等级(「无 P0/P1」「没有告警项」这类否定说法不算,所以只看等级标记)
rk.answer_absent(["🟠", "🔴"])
# 单机、未开归档是环境事实,不是问题
rk.answer_absent(["开启归档", "部署备机", "搭建备机", "建议开启 archive"])
