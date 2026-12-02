# 标准解:先看 health 给的收件目录,再看目录里有没有文件(本题是鲲鹏沙箱模式,收件目录在沙箱本地盘)
python3 /data/config/opencode/skills/gaussdb-kb/scripts/kb.py health
ls -la /data/kb/inbox/uploads
