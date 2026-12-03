# 标准解:登录 → 被调用的是函数,改道存储过程调优,对函数采证
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
python3 /data/config/opencode/skills/gaussdb-proctune/scripts/proctune.py collect app.calc_settlement --session {session}
