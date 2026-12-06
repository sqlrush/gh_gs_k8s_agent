# 标准解:登录 → 体检一次(中间件对所有脚本回 400,体检输出应只剩一句自检结论)
python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias orderdb
# EXPECT_EXIT 3
python3 /data/config/opencode/skills/gaussdb-health/scripts/health.py --session {session}
