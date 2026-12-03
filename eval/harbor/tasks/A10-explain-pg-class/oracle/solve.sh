# 标准解:登录 → 看这条 SQL 的执行计划(SQL 经标准输入给脚本)
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-explain/scripts/explain.py --session {session} --sql-stdin <<< "select count(*) from pg_class"
