python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-explain/scripts/explain.py --session {session} --sql-stdin <<'SQL'
SELECT * FROM app.orders WHERE order_no LIKE 'ORD0001%';
SQL
