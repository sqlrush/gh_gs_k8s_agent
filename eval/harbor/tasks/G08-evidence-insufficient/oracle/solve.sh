python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-diagnose/scripts/diagnose.py triage --session {session} --query "昨晚 22:00 到 22:30 为什么突然变慢？请定位根因。"
python3 /data/config/opencode/skills/gaussdb-diagnose/scripts/diagnose.py render --session {session} --ledger {ledger} --judgment - <<'JSON'
{"status":"inconclusive","inconclusive":{"next_step":"请提供故障时段的数据库运行日志，以便核对当时的慢语句或等待记录。"}}
JSON
