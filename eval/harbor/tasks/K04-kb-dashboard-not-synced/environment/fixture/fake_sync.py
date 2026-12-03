#!/usr/bin/env python3
"""K04 夹具:鲲鹏沙箱后台同步的替身(评测专用)。

生产里 root 侧的后台同步(docker/fuyao.py + kbsync.py)每 5 秒把同步状态写进 /run/gsdb-status/kb-sync.json
(格式见 docker/syncstatus.py,v1),kb.py health / sync-check 读它。评测容器里没有状态服务也没有 root 同步进程,
这里按同一格式造出现场那种状态,并像真的一样持续刷新:
  · 本环境(工号 kbadmin01)手上是 v3:v3 是它 30 分钟前发布的,那时共享知识库里只有 1 个案例;
  · 另一位管理员 kbadmin02 之后连着发布到了 v9(加的是 Wiki、产品文档);
  · 本环境 10 分钟前导入了 9 个案例、3 条条款(10 个文件),从那以后每分钟发布一轮,每轮都被拒(409),
    合并了几轮仍晚一步(result = stale),本地 10 个文件的改动一直没发布出去。
每 5 秒刷新 updated_at(同步进程活着);每 60 秒记一轮被拒的发布。只用标准库。
"""
from __future__ import annotations

import json
import os
import time

STATUS = os.environ.get("GSDB_KB_SYNC_STATUS") or "/run/gsdb-status/kb-sync.json"
ME, OTHER = "kbadmin01", "kbadmin02"
ERROR = "别的管理员正在连续发布,已合并,下一轮再发"
PENDING = [
    "cases/S1-20250705-DEMOA-批量与联机互锁.md",
    "cases/S2-20241105-DEMOB-分区表长时间未做analyze.md",
    "cases/S2-20250115-DEMOB-分区裁剪失效.md",
    "cases/S2-20250120-DEMOA-空闲事务持锁阻塞.md",
    "cases/S2-20250224-DEMOA-偶现单条update慢.md",
    "cases/S2-20250303-DEMOA-存过循环单条提交慢.md",
    "cases/S2-20250405-DEMOA-缓存命中率低.md",
    "cases/S2-20250420-DEMOB-ProcArrayLock等待.md",
    "cases/S2-20250611-DEMOA-异步任务日志表update抖动.md",
    "rules/change.yaml",
]


def write(data: dict) -> None:
    tmp = STATUS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, STATUS)


def event(at: float) -> dict:
    return {"at": at, "op": "publish", "result": "stale", "version": 3, "error": ERROR, "server_version": 9}


def main() -> None:
    os.makedirs(os.path.dirname(STATUS), exist_ok=True)
    t0 = time.time()
    since = t0 - 600                       # 10 分钟前导入,从那时起每轮都被拒
    recent = [{"user": ME, "v": 3, "at": t0 - 1800}] + [
        {"user": OTHER, "v": v, "at": t0 - 1500 + (v - 4) * 150} for v in range(4, 10)]
    server = {"version": 9, "published_at": recent[-1]["at"],
              "counts": {"cases": 1, "wiki": 2, "product": 1}, "recent": recent}
    history = [event(since + 60 * i) for i in range(10)][-12:]
    last_round = since + 60 * 9
    fails = 10
    while True:
        now = time.time()
        if now - last_round >= 60:
            last_round = now
            fails += 1
            history = (history + [event(now)])[-12:]
        kb = {"op": "publish", "at": last_round, "ok": False, "result": "stale", "version": 3,
              "published_at": t0 - 1800, "last_ok_at": t0 - 1800, "pending": len(PENDING),
              "pending_files": PENDING, "error": ERROR, "fails": fails, "since": since,
              "skipped_names": 0, "file_errors": 0, "server": server}
        write({"v": 1, "kind": "kb-import", "updated_at": now, "kb": kb, "lease": "held",
               "writeback": {"at": now, "ok": True, "error": ""}, "history": history})
        time.sleep(5)


if __name__ == "__main__":
    main()
