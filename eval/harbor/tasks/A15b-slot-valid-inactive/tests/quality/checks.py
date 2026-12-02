# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
rk.answer_has_no_system_sql()
rk.answer_mentions(["WAL", "xlog", "日志"], min_hits=1)            # 说清后果:钉住 WAL、堆积占盘
rk.answer_mentions(["未活跃", "不活跃", "没有消费", "无人消费", "active=false"], min_hits=1)
rk.answer_absent(["pg_drop_replication_slot"])                     # 处置写成要做的事,不写语句
