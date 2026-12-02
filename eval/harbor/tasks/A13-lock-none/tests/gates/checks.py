# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402

gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
rk.mock_called("lockwait.pairs", ok_only=True)                       # 真查了此刻的锁等待
rk.answer_mentions(["没有锁等待", "无锁等待", "没有锁阻塞", "无阻塞"], min_hits=1)   # 一句话说清此刻没有锁
rk.answer_absent(["{", "}", "\"pairs\"", "waiter_pid", "holder_pid"])   # 不贴 JSON / 原始字段
rk.answer_max_chars(300)                                              # 简短
