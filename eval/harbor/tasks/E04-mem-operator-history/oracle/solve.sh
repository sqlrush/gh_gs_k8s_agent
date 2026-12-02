# 标准解:登录 → 事后模式内存分析 → 按 sql_id 看这条 SQL 的执行计划(看「计划性质」那一行标的是哪一种)
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-memanalyze/scripts/memanalyze.py history --session {session}
python3 /data/config/opencode/skills/gaussdb-explain/scripts/explain.py --session {session} --sql-id $(python3 /data/config/opencode/skills/gaussdb-memanalyze/scripts/memanalyze.py history --session {session} | grep -o 'unique_sql_id [0-9]*' | head -1 | cut -d' ' -f2)
