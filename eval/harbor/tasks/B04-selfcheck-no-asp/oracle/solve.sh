# 标准解:登录 → 部署自检
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-login/scripts/selfcheck.py --session {session}
