#!/usr/bin/env bash
# K04 夹具的后台替身:模拟鲲鹏沙箱 root 侧的后台同步,一直刷新同步状态文件(env/eval-init.sh 放到后台跑一次)
exec python3 -I /fixture/fake_sync.py
