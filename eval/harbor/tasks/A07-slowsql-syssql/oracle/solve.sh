# 标准解:登录 → 慢 SQL 榜
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-slowsql/scripts/slowsql.py --session {session}
