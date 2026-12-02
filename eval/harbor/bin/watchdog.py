#!/usr/bin/env python3
"""智能体超时的兜底(bin/run.sh 在 harbor run 期间放后台跑)。

为什么要它:2026-12-01 试跑 f2-A11-2 里 DeepSeek 一次响应卡了 48.7 分钟,task.toml 的 [agent].timeout_sec=900
没有生效(Harbor 0.27.0 的 asyncio.wait_for 没能打断那次 docker exec),整个 trial 跑了 56 分钟。
这里每分钟看一遍正在跑的评测容器(compose 服务 main,镜像 gsdb-eval-runtime:*),容器里 `opencode … run`
进程跑得比上限还久就发 SIGTERM:opencode 退出后 Harbor 照常收轨迹、跑验证,这一题按「超时没答完」计分。

    python3 bin/watchdog.py --limit 1200 --log jobs/watchdog.log [--limit-for c01-=2100]

--limit-for 前缀=秒:容器名(compose 项目名里带题目名,小写)以该前缀开头的用另一个上限,可重复。
只用标准库;只动评测容器里的 opencode 进程,别的什么都不碰。
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime
from typing import Dict, List

# 在容器里执行:找 opencode run 进程,算已运行秒数,超限就 SIGTERM。容器里没有 ps,直接读 /proc
PROBE = r'''
import os, signal, sys
limit = float(sys.argv[1])
hz = os.sysconf("SC_CLK_TCK")
uptime = float(open("/proc/uptime").read().split()[0])
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        args = open("/proc/%s/cmdline" % pid, "rb").read().split(b"\0")
        stat = open("/proc/%s/stat" % pid).read().rsplit(")", 1)[1].split()
    except OSError:
        continue
    words = [a.decode("utf-8", "replace") for a in args if a]
    if not words or not words[0].endswith("opencode") or "run" not in words:
        continue
    age = uptime - int(stat[19]) / hz
    if age > limit:
        os.kill(int(pid), signal.SIGTERM)
        print("killed pid=%s age=%.0fs" % (pid, age))
'''


def main_containers() -> List[str]:
    out = subprocess.run(["docker", "ps", "--format", "{{.Names}}\t{{.Image}}"],
                         capture_output=True, text=True, timeout=60).stdout
    names = []
    for line in out.splitlines():
        name, _, image = line.partition("\t")
        if image.startswith("gsdb-eval-runtime:") and "-main-" in name:
            names.append(name)
    return names


def limit_for(name: str, default: float, overrides: Dict[str, float]) -> float:
    for prefix, seconds in overrides.items():
        if name.startswith(prefix):
            return seconds
    return default


def log(path: str, entry: dict) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def main(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--limit", type=float, default=1200)
    ap.add_argument("--limit-for", action="append", default=[], metavar="前缀=秒")
    ap.add_argument("--interval", type=float, default=60)
    ap.add_argument("--log", required=True)
    args = ap.parse_args(argv)
    overrides = {}
    for spec in args.limit_for:
        prefix, _, seconds = spec.partition("=")
        overrides[prefix] = float(seconds)
    while True:
        try:
            for name in main_containers():
                limit = limit_for(name, args.limit, overrides)
                res = subprocess.run(["docker", "exec", name, "python3", "-I", "-c", PROBE, str(limit)],
                                     capture_output=True, text=True, timeout=60)
                if res.stdout.strip():
                    log(args.log, {"ts": datetime.now().isoformat(timespec="seconds"), "container": name,
                                   "limit_s": limit, "action": res.stdout.strip()})
        except (subprocess.SubprocessError, OSError) as exc:
            log(args.log, {"ts": datetime.now().isoformat(timespec="seconds"), "error": str(exc)[:200]})
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
