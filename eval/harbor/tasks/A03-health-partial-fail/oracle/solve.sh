# 标准解:登录 → 体检一次(事务、连接、并发三维的脚本同因失败,其余维度正常出数)
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-health/scripts/health.py --session {session}
