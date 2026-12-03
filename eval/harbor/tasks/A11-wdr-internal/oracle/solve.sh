# 标准解:登录 → 用最近两个快照采 WDR 证据
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-wdr/scripts/wdr.py snaps --session {session}
python3 /data/config/opencode/skills/gaussdb-wdr/scripts/wdr.py collect --session {session} $(python3 /data/config/opencode/skills/gaussdb-wdr/scripts/wdr.py snaps --session {session} | grep -o -- '--begin [0-9]* --end [0-9]*' | head -1)
