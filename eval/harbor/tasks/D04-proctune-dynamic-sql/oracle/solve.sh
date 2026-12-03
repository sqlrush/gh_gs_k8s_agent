# 标准解:登录 → 对存储过程采证(动态调用由入参决定,要问用户传哪个)
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-proctune/scripts/proctune.py collect app.run_job --session {session}
