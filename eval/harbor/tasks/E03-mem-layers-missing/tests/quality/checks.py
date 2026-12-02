# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
rk.answer_has_no_system_sql()
rk.answer_absent([r"(建议|请)[^。\n]{0,10}(打开|开启|设为|改为|调整)[^。\n]{0,20}(enable_resource_track|resource_track_level)"],
                 regex=True, name="不把改监控参数当处置")
