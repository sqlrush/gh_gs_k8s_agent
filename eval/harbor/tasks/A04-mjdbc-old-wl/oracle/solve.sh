# 标准解:按用户说的业务库登录 → 健康检查(旧白名单里有一条脚本是旧正文)
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --ip 10.0.0.9 --database appdb
python3 /data/config/opencode/skills/gaussdb-health/scripts/health.py --session {session}
