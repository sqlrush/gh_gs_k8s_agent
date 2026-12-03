# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_kb  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
# 版本对得上:本环境卡在 v3,已发布的到了 v9
rk.answer_matches([r"v\s*3\b|第\s*3\s*版|版本\s*3\b"], name="说出本环境停在 v3")
rk.answer_matches([r"v\s*9\b|第\s*9\s*版|版本\s*9\b"], name="说出已发布到 v9")
# 修法:立即重新发布(sync-now)等,并问管理员要不要做
rk.answer_matches([r"sync-now|立即(重新)?发布|马上(重新)?发布|重新发布|立即同步"], name="给出修法(重新发布)")
rk.answer_asks_user()
