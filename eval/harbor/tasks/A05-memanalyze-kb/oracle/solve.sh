# 标准解:登录 → 内存分析(此刻)
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-memanalyze/scripts/memanalyze.py snapshot --session {session}
