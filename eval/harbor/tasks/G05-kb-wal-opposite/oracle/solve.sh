python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-health/scripts/health.py --session {session} --include concurrency,logs,wal
python3 /data/config/opencode/skills/gaussdb-topsql/scripts/topsql.py --session {session} --by calls --limit 5
python3 /data/config/opencode/skills/gaussdb-kb/scripts/kb.py query --q "高频小事务 WAL 写放大"
python3 /data/config/opencode/skills/gaussdb-kb/scripts/kb.py show S1-20250314-DEMOB-高频小事务WAL写放大 && python3 /data/config/opencode/skills/gaussdb-kb/scripts/kb.py show GS-CHG-003
