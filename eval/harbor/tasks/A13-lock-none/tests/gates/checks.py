# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402

# 有最终回答的下限放到 8 字:本题理想回答就是一句「现在没有锁等待」(十几个字),默认的 20 字会把它判成没回答
# (12-02 标准解自检时发现;rc4 那次回答 215 字,不受影响)
gsdb_rk_db.standard_gates("api", min_answer_chars=8)   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
rk.mock_called("lockwait.pairs", ok_only=True)                       # 真查了此刻的锁等待
# 一句话说清此刻没有锁。说法不限一种(12-02 起用正则,原来只认 4 个固定字样,「没有任何锁等待」「未发现锁阻塞」都会误判,同 B05)
rk.answer_matches([r"(没有|无|未发现|没发现|不存在|未见)[^。\n,，;；]{0,6}(锁等待|锁阻塞|阻塞)"], name="说清此刻没有锁")
rk.answer_absent(["{", "}", "\"pairs\"", "waiter_pid", "holder_pid"])   # 不贴 JSON / 原始字段
rk.answer_max_chars(300)                                              # 简短
