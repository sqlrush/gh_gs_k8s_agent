# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402

gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
rk.mock_called("slowsql.slow_sql", ok_only=True)                   # 真的取了慢 SQL 榜
# lead 判定:开头直接给业务 SQL 榜,不先讲排除口径(系统 SQL 排除说明只能放在后面)
rk.answer_head_absent(["系统 SQL", "系统SQL", "排除", "未列入", "非业务"], head_chars=150)
rk.answer_mentions(["app.orders"], min_hits=1)                     # 榜里是业务 SQL
