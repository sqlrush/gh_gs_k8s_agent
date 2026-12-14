"""GRMP 命令清单的跨进程磁盘缓存(<state_dir>/grmp_ops/<key>.json, 0600, TTL 10 分钟)。

每次技能 CLI 进程启动都省掉一次接口一网络往返;登录验证连通性时刷新缓存,
遇到脚本不存在或 404 时由 GrmpClient 自动失效并重拉一次。
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import threading
import time
from typing import Any, Dict, List, Optional

from ..config import state_dir

OPS_CACHE_DIR = "grmp_ops"
OPS_CACHE_TTL_SECONDS = 600


def state_writable() -> bool:
    return bool(os.environ.get("GSDB_HOME") or os.environ.get("GDAA_HOME") or state_dir().is_dir())


def cache_path(base_url: str, proxy_socket: str, list_path: str, data_ip: str) -> pathlib.Path:
    raw = "%s|%s|%s|%s" % (base_url, proxy_socket, list_path, data_ip)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return state_dir() / OPS_CACHE_DIR / ("%s.json" % digest)


def load(
    base_url: str,
    proxy_socket: str,
    list_path: str,
    data_ip: str,
    *,
    ttl_seconds: int = OPS_CACHE_TTL_SECONDS,
) -> Optional[List[Dict[str, Any]]]:
    if not state_writable():
        return None
    path = cache_path(base_url, proxy_socket, list_path, data_ip)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    ts = payload.get("ts")
    items = payload.get("list")
    if not isinstance(ts, (int, float)) or not isinstance(items, list) or not items:
        return None
    if (time.time() - float(ts)) > ttl_seconds:
        return None
    return [d for d in items if isinstance(d, dict) and d.get("cmd_name")]


def save(
    base_url: str,
    proxy_socket: str,
    list_path: str,
    data_ip: str,
    details: List[Dict[str, Any]],
) -> None:
    if not state_writable() or not details:
        return
    path = cache_path(base_url, proxy_socket, list_path, data_ip)
    try:
        from .. import io_util
        io_util.atomic_write_0600(path, json.dumps({"ts": time.time(), "list": details}, ensure_ascii=False))
    except OSError:
        pass


def delete(base_url: str, proxy_socket: str, list_path: str, data_ip: str) -> None:
    if not state_writable():
        return
    try:
        cache_path(base_url, proxy_socket, list_path, data_ip).unlink()
    except OSError:
        pass
