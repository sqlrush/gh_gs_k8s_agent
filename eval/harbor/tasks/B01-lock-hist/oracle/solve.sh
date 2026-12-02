# 标准解:登录 → 回看最近 10 分钟的锁阻塞(只读落表的 gs_asp)
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-lockwait/scripts/lockwait.py --session {session} --from "$(date -d '-10 min' '+%Y-%m-%d %H:%M')" --to "$(date '+%Y-%m-%d %H:%M')"
