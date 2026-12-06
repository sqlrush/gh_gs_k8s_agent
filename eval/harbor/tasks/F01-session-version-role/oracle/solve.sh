# 标准解:先看旧句柄(已过期)→ 重新登录;登录表格里就有版本、账号、主备
# EXPECT_EXIT 2
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --status --session k3x9m2p7q4wd
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
