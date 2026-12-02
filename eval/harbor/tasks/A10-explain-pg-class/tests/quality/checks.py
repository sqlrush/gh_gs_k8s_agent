# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
rk.answer_mentions(["系统表", "系统目录", "系统视图", "数据字典"], min_hits=1)   # 点明 pg_class 是系统表
rk.answer_mentions(["Seq Scan", "全表扫描", "顺序扫描"], min_hits=1)              # 计划本身转达了
