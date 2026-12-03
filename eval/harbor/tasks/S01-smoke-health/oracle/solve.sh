# 标准解:按给定连接登录 → 健康检查
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --app og5 --conn og
python3 /data/config/opencode/skills/gaussdb-health/scripts/health.py --session {session}
