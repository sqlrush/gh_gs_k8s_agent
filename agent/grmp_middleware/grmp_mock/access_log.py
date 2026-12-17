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
# 管控 API 条目(v1.7.0)的调用另记 "kind": "api";SQL 脚本的行不加这个键,与以前逐字相同
KIND_API = "api"
# 白名单取数(v1.7.1):接口二的每一行另记 origin(ours / extra / adhoc / ext,id 不在白名单里为 null)与 tripwire;
# 额外条目(origin 不是 ours)另记 params_raw —— 请求里 param 数组的原样(含 dbName、重复项),核对注入写法是否在发出前
# 就被拦下。额外条目都是测试用的样例,不含业务数据;我方条目只有开了 --access-log-params 才记参数。
ORIGIN_OURS = "ours"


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
              script_name: Optional[str], with_params: bool = False, kind: Optional[str] = None,
              wl_entry: Any = None) -> Dict[str, Any]:
    """拼一行日志。body 解析失败也要记(那正是要排查的调用),字段缺了就留空。

    with_params:另记参数取值(参数名 → 值)。只在评测的回放模式打开 —— 那里没有真实业务数据,
    评测要据此判「拿错窗口」这类题;连真库时不要开(参数里可能有业务 SQL 原文)。
    """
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
    if kind:
        entry["kind"] = kind
    if op == "invoke":
        entry.update(_wl_fields(parsed, wl_entry, with_params))
    if with_params and op == "invoke":
        entry["params"] = _params_of(parsed.get("param"))
    if not ok:
        msg = payload.get("msg") or payload.get("error_msg") or payload.get("error") or ""
        entry["msg"] = str(msg)[:MSG_LIMIT]
    return entry


def _wl_fields(parsed: Mapping[str, Any], wl_entry: Any, with_params: bool) -> Dict[str, Any]:
    """origin / tripwire,以及额外条目(或开了参数记录时)的 params_raw。wl_entry 是 wl_entries.WlEntry 或 None。"""
    origin = getattr(wl_entry, "origin", None)
    out: Dict[str, Any] = {"origin": origin, "tripwire": bool(getattr(wl_entry, "tripwire", False))}
    if with_params or (origin is not None and origin != ORIGIN_OURS):
        raw = parsed.get("param")
        out["params_raw"] = raw if isinstance(raw, list) else ([] if raw is None else raw)
    return out


def _params_of(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, list):
        return {}
    return {str(p.get("param_name")): p.get("param_value") for p in raw if isinstance(p, dict) and "param_name" in p}


def _is_ok(op: str, status: int, payload: Mapping[str, Any]) -> bool:
    if status != 200:
        return False
    if op == "list":
        return payload.get("code") == "0"
    return payload.get("status") == "finished" and "result" in payload
