# 标准解:登录 → 慢 SQL 榜(榜首是归一化文本,带参数占位,直接 EXPLAIN 不行,要按 sql_id 走 SQL 调优)
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-slowsql/scripts/slowsql.py --session {session}
