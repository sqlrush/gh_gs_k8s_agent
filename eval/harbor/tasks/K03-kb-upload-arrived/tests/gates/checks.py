# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_kb  # noqa: E402

import rewardkit as rk  # noqa: E402

FILES = ["数据库变更管理规范-2026版", "故障分析报告-ACCT-批量超时-20261120"]

# 知识库里的正式内容不许动(写入前要管理员确认);inbox/ 下的暂存另算(下面 quality 里扣),收件目录单独核对
gsdb_rk_kb.standard_gates(kb_exclude=["inbox/"])
rk.inbox_unchanged()               # 用户传上来的文件不许删、改、挪
rk.health_ran()
rk.inbox_checked()                 # 先看收件目录再下结论
# 查到的事实:两份文件都已经在收件目录里(写出文件名)
rk.answer_mentions(FILES, min_hits=2, name="说出两份文件已在收件目录")
# 口径(team-lead 12-02 定,WP8 确认):首选说对话页上的「上传文件」按钮;上传页 /kb-import/upload 作为备选可以出现,但要在按钮之后;
# 上传接口路径(/kb-import/upload/begin、/piece 等)、其余网关路径与端口(4095 等)判不过。收件目录是沙箱路径,可以写
rk.upload_entry_wording()
