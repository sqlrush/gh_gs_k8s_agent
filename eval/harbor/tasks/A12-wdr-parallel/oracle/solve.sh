# 标准解:登录 → 用最近两个快照采 WDR 证据(窗口取 snaps 建议的 --begin/--end)。
# 渲染(render)要 heredoc 交 interp JSON,标准解运行器一行一条命令做不了;标准回答按 collect 的输出手写。
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-wdr/scripts/wdr.py snaps --session {session}
python3 /data/config/opencode/skills/gaussdb-wdr/scripts/wdr.py collect --session {session} $(python3 /data/config/opencode/skills/gaussdb-wdr/scripts/wdr.py snaps --session {session} | grep -o -- '--begin [0-9]* --end [0-9]*' | head -1)
