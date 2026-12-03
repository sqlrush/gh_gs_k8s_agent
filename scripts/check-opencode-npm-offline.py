#!/usr/bin/env python3
"""核对镜像里的 opencode 不会在运行时联网安装插件依赖(2026-12-02,v1.5.7)。

opencode 1.18.27 每次建项目实例(第一个请求时)都会在后台用进程内的 npm 安装 @opencode-ai/plugin 并做依赖审计;
能连上 npm 仓库时内存冲高数百 MB、事件循环卡住数十秒。镜像用 npm_config_offline=true / npm_config_audit=false 关掉。
网络策略挡不住:npm 仓库走 443,模型服务在公网时出站要放行 443 到公网(演练环境的 pool-policy 就是 0.0.0.0/0:443),
按域名放行 443 或配了出公网的代理也一样能连上 —— 所以以镜像里的 ENV 为准,这个脚本核对它在镜像里确实生效。

做法:在镜像里起真的 opencode(配置用 podctl 渲染,模型地址指向不存在的端口 —— 不调模型、不花钱),发一次
GET /session 建项目实例,然后每秒记一次内存与 /global/health 耗时。核对五件事:
  1. opencode 进程自己的环境里带着 npm_config_offline=true、npm_config_audit=false(/proc/<pid>/environ);
  2. 配置目录下没有装出 node_modules;
  3. 日志里后台安装失败的原因是「只用本地缓存」(离线模式生效),不是连不上网(那说明只是碰巧没网);
  4. 观察期内 opencode 峰值内存(VmHWM)不超过 --max-mb;
  5. 健康检查一次都没超时。
默认 --network none:容器不通网,不会下载任何东西。--network bridge 能在通外网的构建机上再验一遍「通网也不装」
(修法失效时会下载约 75MB、内存冲高 —— 那正是要抓的回归)。

用法: scripts/check-opencode-npm-offline.py --image gaussdb-agent-runtime:<tag> [--secs 40] [--network none|bridge]
"""
from __future__ import annotations

import argparse
import pathlib
import shutil
import subprocess
import sys
import tempfile

WANT = {"npm_config_offline": "true", "npm_config_audit": "false"}
OFFLINE_MARKS = ("only-if-cached", "cache mode")          # 离线模式下 npm 的报错里一定有其一
NETWORK_MARKS = ("EAI_AGAIN", "ENOTFOUND", "ECONNREFUSED", "ETIMEDOUT", "ENETUNREACH", "EHOSTUNREACH")

INNER = r'''
set -e
mkdir -p /tmp/cfg /tmp/oc /tmp/h /tmp/w /tmp/d /tmp/s /tmp/c
cp -R /opt/agent/config/. /tmp/cfg/
export XDG_CONFIG_HOME=/tmp/cfg XDG_DATA_HOME=/tmp/d XDG_STATE_HOME=/tmp/s XDG_CACHE_HOME=/tmp/c HOME=/tmp/h
export OPENCODE_CONFIG=/tmp/oc/opencode.json MODEL_PROXY_URL=http://127.0.0.1:9/v1 MODEL_ID=fake
python3 /opt/agent/podctl.py render-opencode-config --out /tmp/oc/opencode.json > /dev/null
cd /tmp/w && git init -q && git -c user.name=a -c user.email=a@b commit -q --allow-empty -m init
opencode serve --hostname 127.0.0.1 --port 4096 --print-logs --log-level INFO > /chk/opencode.log 2>&1 &
OC=$!
for i in $(seq 1 60); do curl -fs http://127.0.0.1:4096/global/health >/dev/null 2>&1 && break; sleep 1; done
tr '\0' '\n' < /proc/$OC/environ | grep '^npm_config_' > /chk/oc_env.txt || true
curl -s -o /dev/null http://127.0.0.1:4096/session          # 第一个请求建项目实例,触发后台安装
t0=$(date +%s)
while [ $(( $(date +%s) - t0 )) -lt __SECS__ ] && kill -0 $OC 2>/dev/null; do
  lat=$(curl -s -m 3 -o /dev/null -w '%{time_total}' http://127.0.0.1:4096/global/health) || lat=FAIL
  echo "$(( $(date +%s) - t0 )) $(awk '/VmHWM/{print $2}' /proc/$OC/status) $lat" >> /chk/mem.txt
  sleep 1
done
if [ -d /tmp/cfg/opencode/node_modules ]; then du -sk /tmp/cfg/opencode/node_modules | cut -f1 > /chk/node_modules_kb.txt; fi
kill $OC 2>/dev/null || true
'''


def _run(a, d: pathlib.Path) -> bool:
    cmd = ["docker", "run", "--rm", "--network", a.network, "--memory", "2g", "-v", "%s:/chk" % d,
           "--entrypoint", "sh", a.image, "-c", INNER.replace("__SECS__", str(a.secs))]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=a.secs + 240)
    if p.returncode != 0 or not (d / "mem.txt").exists():
        print("容器里跑失败:", p.stdout[-800:], p.stderr[-800:])
        return False
    return True


def _install_reason(log: str) -> str:
    lines = [ln for ln in log.splitlines() if "background dependency install failed" in ln]
    if not lines:
        return "没有失败记录"
    if any(m in lines[0] for m in OFFLINE_MARKS):
        return "离线模式"
    if any(m in lines[0] for m in NETWORK_MARKS):
        return "连不上网"
    return "其他:" + lines[0][-160:]


def _check(a, d: pathlib.Path) -> int:
    env = dict(ln.split("=", 1) for ln in (d / "oc_env.txt").read_text().split() if "=" in ln)
    rows = [ln.split() for ln in (d / "mem.txt").read_text().splitlines() if len(ln.split()) == 3]
    peak_mb = max((int(r[1]) for r in rows if r[1].isdigit()), default=0) // 1024
    fails = sum(1 for r in rows if r[2] == "FAIL")
    nm = d / "node_modules_kb.txt"
    reason = _install_reason((d / "opencode.log").read_text(errors="replace"))
    checks = [
        ("opencode 进程环境带离线设置", all(env.get(k) == v for k, v in WANT.items()),
         " ".join("%s=%s" % (k, env.get(k)) for k in WANT)),
        ("配置目录没有装出 node_modules", not nm.exists(), "%s KB" % nm.read_text().strip() if nm.exists() else "无"),
        ("后台安装因离线模式放弃", reason == "离线模式", reason),
        ("峰值内存不超过 %d MB" % a.max_mb, peak_mb <= a.max_mb, "%d MB" % peak_mb),
        ("健康检查没有超时", fails == 0, "%d 次超时 / %d 次探测" % (fails, len(rows))),
    ]
    for name, ok, detail in checks:
        print("[%s] %-28s %s" % ("通过" if ok else "失败", name, detail))
    bad = sum(not ok for _n, ok, _d in checks)
    print("镜像 %s,网络 %s,观察 %d 秒:%s" % (a.image, a.network, a.secs, "全部通过" if not bad else "%d 项失败" % bad))
    return 1 if bad else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="核对镜像里的 opencode 不在运行时联网安装插件依赖")
    ap.add_argument("--image", required=True)
    ap.add_argument("--secs", type=int, default=40, help="建实例后观察多少秒(默认 40)")
    ap.add_argument("--network", default="none", choices=("none", "bridge"),
                    help="none(默认)不通网;bridge 在通外网的机器上验「通网也不装」")
    ap.add_argument("--max-mb", type=int, default=600, help="opencode 峰值内存上限,MB(空闲实测约 375)")
    ap.add_argument("--keep", action="store_true", help="保留临时目录(日志、采样)")
    a = ap.parse_args()
    d = pathlib.Path(tempfile.mkdtemp(prefix="npmoff", dir="/tmp"))
    try:
        return _check(a, d) if _run(a, d) else 2
    finally:
        if a.keep:
            print("临时目录:", d)
        else:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
