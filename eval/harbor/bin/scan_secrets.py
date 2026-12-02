#!/usr/bin/env python3
"""检查运行产物里有没有混进凭据明文。只报「哪个变量(来自哪个凭据文件)、几个文件」,不打印值、不打印命中内容。

    python3 bin/scan_secrets.py [目录]      默认扫 jobs/

凭据来源:$EVAL_CRED_DIR(默认 ~/.config/gsdb-eval)下的 *.env 与 jobs/*.env(run.sh 给每个作业生成的临时令牌、
一次性库口令)。变量名含 KEY / PASSWORD / TOKEN / SECRET / PROJECT_ID、值不短于 6 个字符的才核对。
所有值编成一个正则,每个文件只读一遍(BSD grep -F -f 一百多个模式扫几百 MB 要好几分钟)。
退出码:0 没发现;1 发现;2 没有可核对的凭据。只用标准库。
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Dict, List

SENSITIVE = re.compile(r"KEY|PASSWORD|TOKEN|SECRET|PROJECT_ID")


def load_secrets(cred_dir: Path) -> Dict[bytes, str]:
    secrets: Dict[bytes, str] = {}
    files = sorted(cred_dir.glob("*.env")) + sorted((cred_dir / "jobs").glob("*.env"))
    for f in files:
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            name, sep, value = line.partition("=")
            if sep and SENSITIVE.search(name) and len(value) >= 6:
                secrets.setdefault(value.encode("utf-8"), "%s(%s)" % (name, f.name))
    return secrets


def scan(root: Path, secrets: Dict[bytes, str]) -> Dict[str, List[str]]:
    pattern = re.compile(b"|".join(re.escape(v) for v in sorted(secrets, key=len, reverse=True)))
    hits: Dict[str, List[str]] = {}
    for dirpath, _dirs, names in os.walk(root):
        for name in names:
            path = Path(dirpath) / name
            try:
                data = path.read_bytes()
            except OSError:
                continue
            for value in {m.group(0) for m in pattern.finditer(data)}:
                hits.setdefault(secrets[value], []).append(str(path))
    return hits


def main(argv: List[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parents[1] / "jobs"
    cred_dir = Path(os.environ.get("EVAL_CRED_DIR") or Path.home() / ".config" / "gsdb-eval")
    secrets = load_secrets(cred_dir)
    if not secrets:
        print("没有可核对的凭据(%s)" % cred_dir)
        return 2
    hits = scan(root, secrets)
    if not hits:
        print("未发现凭据明文(%s,核对了 %d 个值)" % (root, len(secrets)))
        return 0
    for label, files in sorted(hits.items()):
        print("发现 %s 的明文:%d 个文件(自行定位,别贴值)" % (label, len(files)))
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
