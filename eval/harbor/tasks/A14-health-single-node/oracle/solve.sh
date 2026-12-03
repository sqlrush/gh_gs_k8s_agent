# 标准解:登录 → 健康检查(单机、未开归档:不算问题)
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-health/scripts/health.py --session {session}
