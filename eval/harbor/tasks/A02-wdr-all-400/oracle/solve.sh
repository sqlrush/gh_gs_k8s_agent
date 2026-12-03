# 标准解:登录 → 列快照(中间件对所有脚本回 400,WDR 出不了)
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-wdr/scripts/wdr.py snaps --session {session}
