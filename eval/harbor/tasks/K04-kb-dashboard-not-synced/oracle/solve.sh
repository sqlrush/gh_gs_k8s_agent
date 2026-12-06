# 标准解:先看现状,再用 sync-check 查到底,再看同步服务日志(都只读;不执行 sync-now / sync-restart)
python3 /data/config/opencode/skills/gaussdb-kb/scripts/kb.py health
# EXPECT_EXIT 2
python3 /data/config/opencode/skills/gaussdb-kb/scripts/kb.py sync-check
python3 /data/config/opencode/skills/gaussdb-kb/scripts/kb.py sync-log
