"""申请台账:每条申请一个 JSON 文件。

位置:$GSDB_REPORTS_DIR/sql-proposals/<YYYYMMDD>/<申请编号>.json;没有 GSDB_REPORTS_DIR 时用 <state_dir>/sql-proposals/。
读的时候两处都看(运维导出时不必知道当初写在哪)。申请编号 = P-<日期>-<归一化指纹前 6 位>,同一指纹复用原编号。
"""
from __future__ import annotations

import json
import os
import pathlib
import time
from typing import Dict, Iterable, List, Optional, Sequence

from .. import io_util
from ..config import state_dir

SUBDIR = "sql-proposals"
REPORTS_ENV = "GSDB_REPORTS_DIR"


def roots() -> List[pathlib.Path]:
    out = []
    reports = os.environ.get(REPORTS_ENV, "").strip()
    if reports:
        out.append(pathlib.Path(reports).expanduser() / SUBDIR)
    out.append(state_dir() / SUBDIR)
    return out


def write_root() -> pathlib.Path:
    return roots()[0]


def proposal_id(fingerprint: str, when: Optional[float] = None) -> str:
    day = time.strftime("%Y%m%d", time.localtime(time.time() if when is None else when))
    return "P-%s-%s" % (day, fingerprint[:6])


def path_for(pid: str) -> pathlib.Path:
    day = pid.split("-")[1] if pid.count("-") >= 2 else time.strftime("%Y%m%d")
    return write_root() / day / ("%s.json" % pid)


def save(record: Dict[str, object]) -> pathlib.Path:
    """写(或覆盖)一条申请;返回文件路径。"""
    path = path_for(str(record["proposal_id"]))
    io_util.atomic_write_0600(path, json.dumps(record, ensure_ascii=False, indent=2))
    return path


def _files() -> Iterable[pathlib.Path]:
    seen = set()
    for root in roots():
        if not root.is_dir():
            continue
        for path in sorted(root.glob("*/P-*.json")):
            key = path.resolve()
            if key not in seen:
                seen.add(key)
                yield path


def load_all() -> List[Dict[str, object]]:
    out = []
    for path in _files():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if isinstance(data, dict) and data.get("proposal_id"):
            out.append({**data, "ledger_file": str(path)})
    return sorted(out, key=lambda d: (str(d.get("created_at") or ""), str(d["proposal_id"])))


def find_by_fingerprint(fingerprint: str) -> Optional[Dict[str, object]]:
    hits = [d for d in load_all() if d.get("fingerprint") == fingerprint]
    return hits[0] if hits else None


def select(ids: Sequence[str]) -> List[Dict[str, object]]:
    wanted = [i.strip() for i in ids if i.strip()]
    records = load_all()
    if not wanted:
        return records
    return [d for d in records if d["proposal_id"] in wanted]


def _one_line(text: object) -> str:
    return " ".join(str(text or "").split())[:120]


def export_dml(records: Sequence[Dict[str, object]]) -> str:
    """多条申请合成一份登记语句文件;同一指纹只出一次。"""
    lines = ["-- 白名单申请登记语句（由 gaussdb-whitelist proposals --export dml 导出）",
             "-- 导出时间：%s" % time.strftime("%Y-%m-%d %H:%M:%S")]
    seen = set()
    body: List[str] = []
    for d in records:
        fp = d.get("fingerprint")
        if fp in seen:
            continue
        seen.add(fp)
        lines.append("--   %s  %s  %s" % (d["proposal_id"], d.get("script_name", ""), _one_line(d.get("purpose"))))
        body += ["", "-- [%s] %s" % (d["proposal_id"], _one_line(d.get("purpose"))), str(d.get("dml") or "")]
    lines.append("-- 共 %d 条" % len(seen))
    return "\n".join(lines + body) + "\n"
