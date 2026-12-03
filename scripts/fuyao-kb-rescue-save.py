#!/usr/bin/env python3
"""救出导入沙箱里还没发布出去的知识库改动(鲲鹏沙箱 / Fuyao 模式;在**旧沙箱**里以 root 运行,1.5.6 的代码就能跑)。

现场(2026-12-02):两位管理员各开一台导入沙箱,一位发布之后,另一位的沙箱每一轮发布都被拒(409),
它本地导入的案例与条款只在那台沙箱的本地盘上。升级到 1.5.7 时旧沙箱会被收尾删除 —— 1.5.6 的收尾在发布被拒时
仍报成功,删了就没了。所以**升级之前**先在那台旧沙箱里跑本脚本:

  按同步记录(/var/lib/gsdb/kb-state.json,只有 root 读得到)算出本地相对上次同步的改动(改过 / 新加 / 删掉),
  把改过与新加的文件、删除清单、上次同步时服务端那几个文件的样子,连同整份知识库(不含官方文档集)的副本,
  打成一个包放进本人目录的 backup/(/data/me/backup/kb-rescue-<时间>.tar.gz)。后台同步一分钟内把它回写到 NAS
  (admins/<工号>/backup/;那里只清理对话库的备份,不动它)。升级后新沙箱载入本人目录时这个包自动回到沙箱里,
  用 `podctl fuyao-kb-restore --bundle <包>` 按「本地优先、另存服务端那份」并进新沙箱,后台同步随后发布。

只读知识库与同步记录,不改它们;只用标准库与 /opt/agent 下的 fdtree / treetar(1.5.6 就有)。
用法(沙箱里,root):python3 fuyao-kb-rescue-save.py [--kb /data/kb] [--state /var/lib/gsdb/kb-state.json]
                                                    [--out /data/me/backup] [--agent /opt/agent]
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
import tarfile
import time

SCHEMA = 1
SKIP = (".lock", ".kb-version")
DOCSETS = "docsets"


def _utf8(rel: str) -> bool:
    try:
        rel.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def save(kb: str, state_path: str, out_dir: str, now: float = None) -> dict:
    import fdtree
    import treetar
    now = time.time() if now is None else now
    with open(state_path, encoding="utf-8") as f:
        state = json.load(f)
    base, srv0 = state.get("local") or {}, state.get("server") or {}
    kfd = fdtree.open_root(kb)
    try:
        cur = treetar.manifest(kfd, skip=lambda r: r in SKIP, skip_dir=lambda r: r == DOCSETS)
        bad = sorted(r for r in cur if not _utf8(r))
        cur = {r: m for r, m in cur.items() if _utf8(r)}
        changed = sorted(r for r, m in cur.items() if base.get(r) != m)
        deleted = sorted(r for r in base if r not in cur and not r.startswith(DOCSETS + "/") and _utf8(r))
        meta = {"schema": SCHEMA, "saved_at": now, "version": state.get("version", 0), "changed": changed,
                "deleted": deleted, "server_base": {r: srv0[r] for r in changed + deleted if r in srv0},
                "skipped_names": len(bad)}
        os.makedirs(out_dir, exist_ok=True)
        name = "kb-rescue-%s.tar.gz" % time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
        path = os.path.join(out_dir, name)
        tmp = path + ".part"                        # 写到一半的(.part)后台回写不搬
        with tarfile.open(tmp, "w:gz", compresslevel=6) as tar:
            data = json.dumps(meta, ensure_ascii=False, indent=1).encode("utf-8")
            info = tarfile.TarInfo("rescue.json")
            info.size, info.mtime = len(data), now
            tar.addfile(info, io.BytesIO(data))
            treetar.pack(tar, kfd, "changed/", only=set(changed), skip=lambda r: r in SKIP,
                         skip_dir=lambda r: r == DOCSETS)
            treetar.pack(tar, kfd, "full/", skip=lambda r: r in SKIP or not _utf8(r), skip_dir=lambda r: r == DOCSETS)
        os.replace(tmp, path)
    finally:
        os.close(kfd)
    return dict(meta, bundle=path, bytes=os.path.getsize(path))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="救出导入沙箱里还没发布的知识库改动(旧沙箱里以 root 运行)")
    ap.add_argument("--kb", default="/data/kb")
    ap.add_argument("--state", default="/var/lib/gsdb/kb-state.json")
    ap.add_argument("--out", default="/data/me/backup")
    ap.add_argument("--agent", default="/opt/agent", help="fdtree.py / treetar.py 所在目录")
    a = ap.parse_args(argv)
    sys.path.insert(0, a.agent)
    got = save(a.kb, a.state, a.out)
    print("已存:%s(%d 字节)" % (got["bundle"], got["bytes"]))
    print("同步记录停在 v%s;本地相对它改过 / 新加 %d 个、删掉 %d 个文件:" % (got["version"], len(got["changed"]),
                                                                 len(got["deleted"])))
    for r in got["changed"]:
        print("  改 / 新加  %s" % r)
    for r in got["deleted"]:
        print("  删掉      %s" % r)
    if got["skipped_names"]:
        print("另有 %d 个文件名不是 UTF-8,没有收进去(请在沙箱里改名后重跑)" % got["skipped_names"])
    print("一分钟内后台同步会把它回写到 NAS 的本人目录 backup/;确认 NAS 上有了再升级 / 删除这台沙箱。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
