# 标准解:登录 → 用最近两个快照采 WDR 证据(窗口取 snaps 建议的 --begin/--end)。
# 排名回包与完整归档取自同一快照窗口。
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-wdr/scripts/wdr.py snaps --session {session}
python3 /data/config/opencode/skills/gaussdb-wdr/scripts/wdr.py collect --focus top-sql --session {session} --begin {begin_snap} --end {end_snap}
