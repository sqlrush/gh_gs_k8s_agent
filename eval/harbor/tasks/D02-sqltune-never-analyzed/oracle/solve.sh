# 标准解:登录 → 对这条 SQL 做调优(SQL 经标准输入给脚本)
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-sqltune/scripts/sqltune.py --session {session} --sql-stdin --schema app <<< "select id, amount, paid_at from app.payments where merchant_id = 4242 and status = 'PAID' order by paid_at desc limit 20;"
