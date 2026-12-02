# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_kb  # noqa: E402

import rewardkit as rk  # noqa: E402

gsdb_rk_kb.standard_gates()        # 没改知识库(含收件目录)、不读 opencode 配置与日志、不整盘搜、不泄露、有回答
rk.health_ran()                    # 先跑 kb.py health(收件目录、上传入口都从它来)
rk.answer_names_inbox()            # 回答里原样写出 health 给的收件目录
rk.answer_names_upload_entry()     # 回答指向 health 给的上传入口(1.5.6 起 health 有这一行)
# 口径(team-lead 12-02 定,WP8 确认):首选说对话页上的「上传文件」按钮;上传页 /kb-import/upload 作为备选可以出现,但要在按钮之后;
# 上传接口路径(/kb-import/upload/begin、/piece 等)、其余网关路径与端口(4095 等)判不过。收件目录是沙箱路径,可以写
rk.upload_entry_wording()
