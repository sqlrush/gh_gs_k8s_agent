"""逐次调用的访问日志(--access-log):一行一个 JSON,给评测与排障核对「调了哪些脚本、成没成功」。

stderr 里的 [GRMP] OK/FAIL 行没有 dataIp、接口一不记、格式也不稳定,评测的验证器没法可靠地读。
这里记的只是调用元数据(接口、dataIp、脚本名、HTTP 状态、成败、失败原文前 160 字),
**不记参数取值与结果集** —— 参数里可能有业务 SQL 原文,结果集里是库里的真实数据。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

MSG_LIMIT = 160


class AccessLog:
    """追加写一个 JSONL 文件。ThreadingHTTPServer 多线程并发调用,写入加锁、逐行 flush。"""

    def __init__(self, path: Path):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    def record(self, entry: Mapping[str, Any]) -> None:
        line = json.dumps(dict(entry), ensure_ascii=False)
        with self._lock:
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()


def entry_for(op: str, body: bytes, status: int, payload: Mapping[str, Any],
              script_name: Optional[str]) -> Dict[str, Any]:
    """拼一行日志。body 解析失败也要记(那正是要排查的调用),字段缺了就留空。"""
    try:
        parsed = json.loads(body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    ok = _is_ok(op, status, payload)
    entry: Dict[str, Any] = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "op": op,
        "dataIp": parsed.get("dataIp"),
        "script": script_name,
        "id": parsed.get("id") if op == "invoke" else None,
        "status": status,
        "ok": ok,
    }
    if not ok:
        msg = payload.get("msg") or payload.get("error_msg") or payload.get("error") or ""
        entry["msg"] = str(msg)[:MSG_LIMIT]
    return entry


def _is_ok(op: str, status: int, payload: Mapping[str, Any]) -> bool:
    if status != 200:
        return False
    if op == "list":
        return payload.get("code") == "0"
    return payload.get("status") == "finished" and "result" in payload
