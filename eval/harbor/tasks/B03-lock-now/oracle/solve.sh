# 标准解:登录 → 查此刻的锁等待(谁挡了谁)
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-lockwait/scripts/lockwait.py --session {session}
