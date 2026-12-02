python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-health/scripts/health.py --session {session} --from "$(date -d '-5 min' '+%Y-%m-%d %H:%M')" --to "$(date -d '-1 min' '+%Y-%m-%d %H:%M')"
